"""beacon_obtain_code_snippet.py

Beacon-aware helpers for working with source files and NEXUS beacons.

This module currently focuses on the lowest-risk, most immediately useful
capability:

  • **Extracting code/doc snippets around a given beacon id** from a
    single source file (Python, Markdown, SQL, shell), with context lines.

This is deliberately local-only and has **no Workflowy writes** – it only
reads the filesystem and prints snippets. That gives you a usable, beacon-
aware workflow without needing to depend on the installed workflowy_mcp
configuration in this script.

---------------------------------------------------------------------
FUTURE DESIGN (documented for later QUILLSTORMS, not implemented here)
---------------------------------------------------------------------

A future sibling implementation (inside the MCP server/client) will add a
true per-file refresh mode that talks to Workflowy and applies the
AST+beacon + Notes salvage algorithm we discussed:

Per-file beacon-aware refresh of a Workflowy file node from its source file.

Goal:
- Given a Workflowy FILE node UUID that represents a Cartographer-mapped
  source file (Python/Markdown/SQL), and
- Given that the file on disk has been edited (including beacon comments),

Refresh ONLY that one file node in Workflowy by:
  1. Parsing the source file using the same Cartographer logic used by
     `nexus_map_codebase.py` (AST + beacon parsing).
  2. Rebuilding the AST + beacon subtree under that file node in Workflowy.
  3. Salvaging and re-attaching any user-owned Notes[...] subtrees under
     beacons whose `id=...` did not change.

Invariants for that future mode:
- Files remain the source of truth for structure (classes, functions,
  headings, beacons). The Workflowy subtree for a file is a projection +
  manual Notes.
- Manual content must live under nodes whose *name*, after stripping any
  leading emoji and whitespace, begins with "Notes" (case-insensitive).
  All descendants of such a node are treated as user-owned.
- That future logic will live inside the MCP client/server (e.g. a
  WorkFlowyClient method + @mcp.tool wrapper), *not* in this CLI script.

For now, this file implements the safer subset:
  **beacon-based snippet extraction from files**.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

# Ensure we can import nexus_map_codebase from the same directory
# (both scripts live at the project root, alongside each other).
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

try:
    # Local Cartographer implementation (no Workflowy calls)
    import nexus_map_codebase  # type: ignore[import]
except Exception as e:  # noqa: BLE001
    print(
        f"[beacon_obtain_code_snippet] ERROR: Could not import nexus_map_codebase from {_THIS_DIR}: {e}",
        file=sys.stderr,
    )
    nexus_map_codebase = None  # type: ignore[assignment]


# SNIPPET ENGINE CORE PLAN:
# This file is the portable snippet-resolution engine for Cartographer-mapped
# files. Preserve multi-language beacon, AST, and MD_PATH snippet extraction
# as a Core v1 capability.
# @beacon[
#   id=bocsv1@file-core,
#   role=🔱 core keeper: beacon-aware snippet extraction engine across mapped source files,
#   slice_labels=nexus-portability,nexus-core-v1,carto-fwd-source,
#   kind=span,
#   show_span=false,
# ]
# SPLIT BOUNDARY:
# NotesMapping and the SHA1/hash-guard scaffold point toward per-file refresh
# and Notes salvage. Keep them if convenient, but they can move alongside the
# F12 refresh subsystem without changing the core snippet engine contract.
# @beacon[
#   id=bocsv1@refresh-scaffold-boundary,
#   role=boundary split: future per-file refresh scaffold and hash guard beside snippet engine,
#   slice_labels=nexus-portability,nexus-split-boundary,
#   kind=span,
#   show_span=false,
# ]
@dataclass
# @beacon[
#   id=auto-beacon@NotesMapping-kcvi,
#   role=NotesMapping,
#   slice_labels=ra-notes,
#   kind=ast,
# ]
class NotesMapping:
    """(Reserved for future per-file refresh mode inside MCP code).

    Mapping from beacon_id -> list of Workflowy node ids for Notes subtrees.
    Not used in this CLI; kept to reflect the planned API shape.
    """

    by_beacon_id: Dict[str, List[str]]


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------


def compute_sha1(path: str) -> str:
    """Compute SHA1 of a file's bytes (hex string).

    Kept because the per-file refresh design uses a hash guard to skip work
    when the source file has not changed.
    """

    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


# @beacon-close[
#   id=bocsv1@refresh-scaffold-boundary,
# ]
def _read_lines(path: str) -> List[str]:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().splitlines()


# CORE V1 KEEPER:
# Preserve the multi-language snippet engine: AST heuristics plus beacon/span
# extraction for Python, JS/TS, Vue, Markdown, YAML, SQL, and shell.
# @beacon[
#   id=bocsv1@multilang-resolution-core,
#   role=🔱 core keeper: multi-language ast and beacon span resolution helpers,
#   slice_labels=nexus-portability,nexus-core-v1,carto-fwd-source,
#   kind=span,
#   show_span=false,
# ]
#
# AST node resolver — consolidated multi-language implementation.
#
# The Python and JS/TS resolvers used to be ~300-line near-duplicates of each
# other (see git history before this consolidation). The only material
# differences were:
#   1. Which outline parser to call (parse_file_outline vs parse_js_ts_outline)
#   2. Which language keywords _classify_node_name should recognize
#      (Python: "class", "async def", "def"; JS/TS: "class", "function", "method")
#   3. A cosmetic error-message label
#
# Everything else — the normalize/extract-parent-classes/iter-nodes/build-
# candidates/make-snippet helpers and the 3-stage matching pipeline plus the
# token-search fallback — was byte-for-byte identical between the two
# resolvers. We now share that body via _resolve_ast_node_heuristic_shared and
# keep two thin wrappers so the dispatch site stays readable.


# @beacon[
#   id=auto-beacon@_normalize_core_name-shrd,
#   role=_normalize_core_name,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _normalize_core_name(raw: str) -> str:
    """Strip leading decoration/emoji and trailing #tags from a node name.

    Identical for Python and JS/TS — emoji conventions, hashtag suffixes, and
    the leading-alnum-or-underscore-or-dollar rule are all language-agnostic.
    """
    name = (raw or "").strip()
    if not name:
        return ""
    # Strip leading non-alphanumeric decoration / emoji.
    i = 0
    while i < len(name) and not (name[i].isalnum() or name[i] in {"_", "$"}):
        i += 1
    name = name[i:].lstrip()
    # Drop trailing hashtag tags (e.g. "#model-forward").
    tokens = name.split()
    while tokens and tokens[-1].startswith("#"):
        tokens.pop()
    return " ".join(tokens).strip()


# @beacon[
#   id=auto-beacon@_classify_python_node_name-shrd,
#   role=_classify_python_node_name,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _classify_python_node_name(raw: str) -> Tuple[str | None, str | None]:
    """Recognize Python keyword forms: ``class Foo``, ``async def foo``, ``def foo``."""
    core = _normalize_core_name(raw)
    if not core:
        return None, None
    lower = core.lower()
    # class Foo
    if lower.startswith("class "):
        rest = core[len("class ") :].strip()
        simple = rest.split("(", 1)[0].strip() or None
        return simple, "class"
    # async def foo(...)
    if lower.startswith("async def "):
        rest = core[len("async def ") :].strip()
        simple = rest.split("(", 1)[0].strip() or None
        return simple, "async_function"
    # def foo(...)
    if lower.startswith("def "):
        rest = core[len("def ") :].strip()
        simple = rest.split("(", 1)[0].strip() or None
        return simple, "function"
    # Fallback: treat as function if it looks like name(...)
    if "(" in core and ")" in core:
        simple = core.split("(", 1)[0].strip() or None
        return simple, "function"
    # Constant / attribute style (e.g. CONSTANT_NAME)
    return core.split()[0].strip(), "const"


# @beacon[
#   id=auto-beacon@_classify_js_ts_node_name-shrd,
#   role=_classify_js_ts_node_name,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _classify_js_ts_node_name(raw: str) -> Tuple[str | None, str | None]:
    """Recognize JS/TS keyword forms: ``class Foo``, ``function foo``, ``method foo``."""
    core = _normalize_core_name(raw)
    if not core:
        return None, None
    lower = core.lower()
    if lower.startswith("class "):
        rest = core[len("class ") :].strip()
        simple = rest.split("(", 1)[0].strip() or None
        return simple, "class"
    if lower.startswith("function "):
        rest = core[len("function ") :].strip()
        simple = rest.split("(", 1)[0].strip() or None
        return simple, "function"
    if lower.startswith("method "):
        rest = core[len("method ") :].strip()
        simple = rest.split("(", 1)[0].strip() or None
        return simple, "method"
    if "(" in core and ")" in core:
        simple = core.split("(", 1)[0].strip() or None
        return simple, "function"
    return core.split()[0].strip(), "const"


# @beacon[
#   id=auto-beacon@_extract_parent_classes-shrd,
#   role=_extract_parent_classes,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _extract_parent_classes(raw_parents: List[str]) -> List[str]:
    """Pull bare class names from a list of parent-node display labels.

    Identical for Python and JS/TS — the parent chain is expressed via the
    same ``class Foo`` prefix in both languages' outline display labels.
    """
    classes: List[str] = []
    for raw in raw_parents:
        core = _normalize_core_name(raw)
        if not core:
            continue
        lower = core.lower()
        if lower.startswith("class "):
            rest = core[len("class ") :].strip()
            cname = rest.split("(", 1)[0].strip()
            if cname:
                classes.append(cname)
    return classes


# @beacon[
#   id=auto-beacon@_iter_outline_nodes-shrd,
#   role=_iter_outline_nodes,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _iter_outline_nodes(nodes: Iterable[dict]) -> Iterable[dict]:
    """Yield every dict in a NEXUS outline tree (pre-order)."""
    for n in nodes or []:
        if isinstance(n, dict):
            yield n
            for ch in n.get("children") or []:
                if isinstance(ch, dict):
                    yield from _iter_outline_nodes([ch])


# @beacon[
#   id=auto-beacon@_build_candidates_list-shrd,
#   role=_build_candidates_list,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _build_candidates_list(cands: List[dict]) -> List[dict]:
    """Reduce candidate dicts to the minimal shape returned in ``metadata['candidates']``."""
    out: List[dict] = []
    for c in cands:
        out.append(
            {
                "ast_qualname": c.get("ast_qualname"),
                "ast_type": c.get("ast_type"),
                "start_line": c.get("start"),
                "end_line": c.get("end"),
            }
        )
    return out


# @beacon[
#   id=auto-beacon@_resolve_ast_node_heuristic_shared-shrd,
#   role=_resolve_ast_node_heuristic_shared,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _resolve_ast_node_heuristic_shared(
    file_path: str,
    node_name: str,
    parent_names: List[str],
    context: int,
    *,
    parse_outline_fn,
    classify_node_name_fn,
    language_label: str,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    """Shared AST-node resolver body for Python and JS/TS.

    Args:
        file_path: Absolute path to the source file.
        node_name: Display label for the AST node to resolve (e.g.
            ``"def foo(x)"`` or ``"function foo(x)"``).
        parent_names: Parent-node display labels (used to derive the parent
            class chain for qualname matching).
        context: Number of lines of padding to include above/below the
            resolved core span.
        parse_outline_fn: Language-specific outline parser. Must accept
            ``(file_path)`` and return a list of NEXUS outline dicts.
        classify_node_name_fn: Language-specific name classifier. Must accept
            a raw display label and return ``(simple_name, expected_type)``.
        language_label: Human-readable language tag woven into the
            no-search-token RuntimeError message (e.g. ``"AST"`` or
            ``"JS/TS AST"``). Cosmetic only.

    Returns: ``(start, end, lines, core_start, core_end, beacon_line, metadata)``.

    ``metadata`` includes:
        - ``resolution_strategy``: ``"ast_qualname_exact" | "ast_qualname_prefix" |
          "ast_simple_name" | "token_search"``
        - ``confidence``: 0.0–1.0
        - ``ambiguity``: ``"none" | "auto_resolved" | "disambiguation_needed"``
        - ``candidates``: list of dicts (when ambiguous)
    """
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    lines = _read_lines(file_path)
    n = len(lines)

    try:
        outline_nodes = parse_outline_fn(file_path)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"Failed to parse {language_label} outline for {file_path}: {e}"
        ) from e

    metadata: dict = {
        "resolution_strategy": None,
        "confidence": 0.0,
        "ambiguity": "none",
        "candidates": None,
    }

    simple_name, expected_type = classify_node_name_fn(node_name)
    parent_classes = _extract_parent_classes(parent_names or [])

    qual_parts: List[str] = []
    if parent_classes:
        qual_parts.extend(parent_classes)
    if simple_name:
        qual_parts.append(simple_name)
    intended_qualname = ".".join(qual_parts) if qual_parts else None

    ast_candidates: List[dict] = []
    for node in _iter_outline_nodes(outline_nodes):
        qual = node.get("ast_qualname")
        if not isinstance(qual, str) or not qual:
            continue
        node_type = node.get("ast_type")
        start = node.get("orig_lineno_start_unused")
        end = node.get("orig_lineno_end_unused") or start
        if not isinstance(start, int) or start <= 0:
            continue
        if not isinstance(end, int) or end < start:
            end = start
        simple = qual.split(".")[-1]
        parents = qual.split(".")[:-1]
        ast_candidates.append(
            {
                "node": node,
                "ast_qualname": qual,
                "ast_type": node_type,
                "simple_name": simple,
                "parent_parts": parents,
                "start": start,
                "end": end,
            }
        )

    # @beacon[
    #   id=auto-beacon@_resolve_ast_node_heuristic_shared._make_snippet-shrd,
    #   role=_resolve_ast_node_heuristic_shared._make_snippet,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _make_snippet(
        cand: dict,
        strategy: str,
        confidence: float,
        ambiguity: str,
        all_candidates: List[dict] | None = None,
    ) -> Tuple[int, int, List[str], int, int, int, dict]:
        core_start = int(cand["start"])
        core_end = int(cand["end"])
        start_line = max(1, core_start - context)
        end_line = min(n, core_end + context)
        meta = {
            "resolution_strategy": strategy,
            "confidence": confidence,
            "ambiguity": ambiguity,
            "candidates": _build_candidates_list(all_candidates) if all_candidates else None,
        }
        return start_line, end_line, lines, core_start, core_end, core_start, meta

    # Stage 1: exact ast_qualname match
    if intended_qualname:
        exact = [
            c
            for c in ast_candidates
            if c["ast_qualname"] == intended_qualname
            and (expected_type is None or c.get("ast_type") == expected_type)
        ]
        if exact:
            ambiguity = "none" if len(exact) == 1 else "auto_resolved"
            return _make_snippet(exact[0], "ast_qualname_exact", 1.0, ambiguity, exact)

    # Stage 2: parent class chain prefix + simple name
    if simple_name and parent_classes:
        prefix_matches: List[dict] = []
        for c in ast_candidates:
            if c["simple_name"] != simple_name:
                continue
            parents = c["parent_parts"] or []
            if len(parents) >= len(parent_classes) and parents[-len(parent_classes) :] == parent_classes:
                if expected_type is None or c.get("ast_type") == expected_type:
                    prefix_matches.append(c)
        if prefix_matches:
            ambiguity = "none" if len(prefix_matches) == 1 else "auto_resolved"
            return _make_snippet(prefix_matches[0], "ast_qualname_prefix", 0.9, ambiguity, prefix_matches)

    # Stage 3: simple-name-only match within same ast_type
    if simple_name:
        simple_matches: List[dict] = []
        for c in ast_candidates:
            if c["simple_name"] != simple_name:
                continue
            if expected_type is not None and c.get("ast_type") != expected_type:
                continue
            simple_matches.append(c)
        if simple_matches:
            ambiguity = "none" if len(simple_matches) == 1 else "auto_resolved"
            return _make_snippet(simple_matches[0], "ast_simple_name", 0.7, ambiguity, simple_matches)

    # Final fallback: token search based on node_name
    search_text = _normalize_core_name(node_name)
    if "(" in search_text:
        search_text = search_text.split("(", 1)[0].strip()
    if not search_text:
        raise RuntimeError(
            "Cannot derive search token from node name %r for %s resolution"
            % (node_name, language_label)
        )

    anchor: int | None = None
    for idx, line in enumerate(lines, start=1):
        if search_text in line:
            anchor = idx
            break

    if anchor is None:
        raise RuntimeError(
            f"Search token {search_text!r} not found in file {file_path!r}"
        )

    core_start = anchor
    core_end = anchor
    start_line = max(1, core_start - context)
    end_line = min(n, core_end + context)
    metadata["resolution_strategy"] = "token_search"
    metadata["confidence"] = 0.4
    metadata["ambiguity"] = "none"
    metadata["candidates"] = None
    return start_line, end_line, lines, core_start, core_end, core_start, metadata


# @beacon[
#   id=carto-js-ts@_python_resolve_ast_node_heuristic,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-ast-py,f9-f12-handlers,ra-reconcile,carto-fwd-source,
#   kind=span,
# ]
# Phase 3 JS/TS: Python AST heuristic template.
# Reference for a future JS/TS heuristic helper that will resolve
# JS/TS AST nodes (by node_name + parent_names) to snippets using
# Tree-sitter-based outlines.
# @beacon[
#   id=auto-beacon@_python_resolve_ast_node_heuristic-3t00,
#   role=_python_resolve_ast_node_heuristic,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _python_resolve_ast_node_heuristic(
    file_path: str,
    node_name: str,
    parent_names: List[str],
    context: int,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    """Resolve a non-beacon Python AST node to a snippet using AST qualname matching.

    Returns: (start, end, lines, core_start, core_end, beacon_line, metadata)

    Where metadata includes:
    - resolution_strategy: "ast_qualname_exact" | "ast_qualname_prefix" | "ast_simple_name" | "token_search"
    - confidence: 0.0-1.0
    - ambiguity: "none" | "auto_resolved" | "disambiguation_needed"
    - candidates: list of dicts (when ambiguous)

    Implementation: thin wrapper over _resolve_ast_node_heuristic_shared with
    the Python outline parser and the Python keyword classifier. See the
    shared resolver's docstring for the matching pipeline.
    """
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    # @beacon[
    #   id=carto-js-ts@_python_resolve_ast_node_heuristic-TEST,
    #   role=🔱 carto-js-ts-TEST,
    #   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-ast-py,f9-f12-handlers,ra-reconcile,carto-fwd-source,
    #   kind=span,
    # ]
    # Span anchor preserved across the consolidation refactor. Used by the
    # carto-js-ts test slice to track this resolver's identity in Workflowy.
    # @beacon-close[
    #   id=carto-js-ts@_python_resolve_ast_node_heuristic-TEST,
    # ]

    return _resolve_ast_node_heuristic_shared(
        file_path,
        node_name,
        parent_names,
        context,
        parse_outline_fn=nexus_map_codebase.parse_file_outline,  # type: ignore[attr-defined]
        classify_node_name_fn=_classify_python_node_name,
        language_label="AST",
    )


# @beacon[
#   id=carto-js-ts@_js_ts_resolve_ast_node_heuristic,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-ast-js-ts,f9-f12-handlers,ra-reconcile,carto-fwd-source,
#   kind=span,
# ]
# Phase 3 JS/TS: JS/TS AST heuristic helper.
# Resolves JS/TS AST nodes (by node_name + parent_names) to snippets using
# Tree-sitter-based outlines produced by parse_js_ts_outline.
# @beacon[
#   id=auto-beacon@_js_ts_resolve_ast_node_heuristic-5vcf,
#   role=_js_ts_resolve_ast_node_heuristic,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _js_ts_resolve_ast_node_heuristic(
    file_path: str,
    node_name: str,
    parent_names: List[str],
    context: int,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    """Resolve a non-beacon JS/TS AST node to a snippet using AST qualname matching.

    Returns the same tuple shape as :func:`_python_resolve_ast_node_heuristic`.

    Implementation: thin wrapper over _resolve_ast_node_heuristic_shared with
    the JS/TS outline parser and the JS/TS keyword classifier. See the shared
    resolver's docstring for the matching pipeline.
    """
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    return _resolve_ast_node_heuristic_shared(
        file_path,
        node_name,
        parent_names,
        context,
        parse_outline_fn=nexus_map_codebase.parse_js_ts_outline,  # type: ignore[attr-defined]
        classify_node_name_fn=_classify_js_ts_node_name,
        language_label="JS/TS AST",
    )


# ---------------------------------------------------------------------------
# Python beacon snippet extraction
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@_python_find_closing_beacon_span-6az7,
#   role=ƒ _python_find_closing_beacon_span(lines: List[str], beacons: List[dict], target_id: str),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _python_find_closing_beacon_span(
    lines: List[str],
    beacons: List[dict],
    target_id: str,
) -> Optional[Tuple[int, int]]:
    """If there are two snippet-less beacons with the same id, treat them as
    an open/close delimiter pair and return a (start_line, end_line) span.

    Semantics (snippet-only, local to this CLI):
    - We scan the parsed beacon list for entries whose id matches target_id.
    - If the first two matches both have no start_snippet/end_snippet, we
      treat the first as the opener and the second as the closer.
    - The content span is:
        (end_of_open_block + 1) .. (close_comment_line - 1)
      where end_of_open_block is the line whose text contains "]" in the
      beacon block that starts at open_comment_line.
    - If that range is empty or inverted, we return None and let the caller
      fall back to existing heuristics.
    """

    # @beacon[
    #   id=auto-beacon@_python_find_closing_beacon_span._block_end_lineno-6i2j,
    #   role=_python_find_closing_beacon_span._block_end_lineno,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _block_end_lineno(comment_line: int) -> int:
        j = max(1, int(comment_line))
        n = len(lines)
        while j <= n:
            raw = lines[j - 1].lstrip()
            # For Python, beacon metadata lines are usually comments starting
            # with '#', but we only care about the first line that contains ']'.
            body = raw.lstrip("#").lstrip() if raw.startswith("#") else raw
            if "]" in body:
                return j
            j += 1
        return int(comment_line) or 1

    tid = target_id.strip()
    if not tid:
        return None

    # Find the first snippet-less opener for this id in the parsed beacons.
    open_b: Optional[dict] = None
    for b in beacons:
        bid = (b.get("id") or "").strip()
        if bid != tid:
            continue
        if b.get("start_snippet") or b.get("end_snippet"):
            continue
        open_b = b
        break

    if not open_b:
        return None

    open_comment = int(open_b.get("comment_line") or 1)
    open_end = _block_end_lineno(open_comment)
    n = len(lines)

    # Scan forward for a @beacon-close[...] block with matching id.
    j = open_end + 1
    while j <= n:
        raw = lines[j - 1].lstrip()
        if raw.startswith("#"):
            body = raw.lstrip("#").lstrip()
        else:
            body = raw

        if "@beacon-close[" not in body:
            j += 1
            continue

        # Collect full close block
        block_lines: List[str] = [body]
        close_comment = j
        k = j + 1
        while k <= n:
            raw2 = lines[k - 1].lstrip()
            if raw2.startswith("#"):
                body2 = raw2.lstrip("#").lstrip()
            else:
                body2 = raw2
            block_lines.append(body2)
            if "]" in body2:
                break
            k += 1

        # Parse fields to get id
        fields: Dict[str, str] = {}
        inner = block_lines[1:-1] if len(block_lines) >= 2 else []
        for raw_line in inner:
            text = raw_line.strip()
            if not text or text.startswith("@beacon-close"):
                continue
            while text and text[-1] in ",]":
                text = text[:-1].rstrip()
            if not text or "=" not in text:
                continue
            key, val = text.split("=", 1)
            key = key.strip()
            val = val.strip()
            if (val.startswith("\"") and val.endswith("\"")) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            fields[key] = val

        close_id = (fields.get("id") or "").strip()
        if close_id == tid:
            core_lo = open_end + 1
            core_hi = close_comment - 1
            if core_lo <= core_hi:
                return core_lo, core_hi

        j = k + 1

    return None


# @beacon[
#   id=model:forward@1,
#   role=ƒ _python_find_ast_node_for_beacon(outline_nodes: List[dict], beacon_id: str),
#   slice_labels=model-forward,ra-snippet-range-ast-beacon-py,carto-fwd-source,
#   kind=ast,
# ]
def _python_find_ast_node_for_beacon(
    outline_nodes: List[dict], beacon_id: str
) -> Optional[dict]:
    """Search the Cartographer AST outline tree for an AST beacon with id.

    We rely on nexus_map_codebase.apply_python_beacons behavior:
    - For kind=ast beacons, it appends a block like:

        BEACON (AST)
        id: model:forward@1
        role: model:forward
        slice_labels: model-forward
        kind: ast

      into the node's note.

    We scan all nodes' notes for such a block and match the id.
    """

    # @beacon[
    #   id=auto-beacon@_python_find_ast_node_for_beacon.iter_nodes-aphb,
    #   role=_python_find_ast_node_for_beacon.iter_nodes,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def iter_nodes(nodes: Iterable[dict]) -> Iterable[dict]:
        for n in nodes:
            if isinstance(n, dict):
                yield n
                for ch in n.get("children") or []:
                    if isinstance(ch, dict):
                        yield from iter_nodes([ch])

    target = beacon_id.strip()
    for node in iter_nodes(outline_nodes):
        note = node.get("note") or ""
        if "BEACON (AST)" not in note:
            continue
        for line in str(note).splitlines():
            stripped = line.strip()
            if stripped.startswith("id:"):
                val = stripped.split(":", 1)[1].strip()
                if val == target:
                    return node
    return None


# @beacon[
#   id=auto-beacon@_python_comment_block_span-7bt5,
#   role=ƒ _python_comment_block_span(lines: List[str], comment_line: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _python_comment_block_span(
    lines: List[str],
    comment_line: int,
) -> Optional[Tuple[int, int]]:
    """Return (top, bottom) of the Python comment block around a beacon.

    Walks contiguous '#' comment lines (regardless of whether their body is
    empty) above and below the beacon's metadata block. Blank lines between
    consecutive '#' lines are skipped but do NOT terminate the walk. The walk
    terminates on the first line that is neither blank nor a '#' comment.

    Semantics:
    - Start from the beacon's comment_line.
    - Find the end of the @beacon[...] metadata block (first line containing ']').
    - ABOVE: walk upward through contiguous '#' lines and blank lines until
      a non-'#'-non-blank line is encountered. The topmost '#' line found is
      returned as ``top``.
    - BELOW: same walk downward from end-of-metadata-block. The bottommost
      '#' line found is returned as ``bottom``.

    Empty-body '#' separator lines (e.g. a lone ``#`` between paragraphs in
    a long comment block) are INCLUDED in the returned span. Earlier versions
    of this function treated empty-body '#' lines as paragraph separators
    that terminated the walk; that subtle heuristic produced surprising
    snippet results (the snippet would start mid-paragraph when the human
    above the function had structured their comments into multiple
    paragraphs separated by lone '#' lines) and was inconsistent with the
    Cartographer slurp walkers, which always walk through such separators.
    The function now slurps the entire contiguous '#'-and-blank region above
    or below the beacon as one block.

    Returns None if no '#' comment lines are found above OR below.
    """

    n = len(lines)
    if comment_line <= 0 or comment_line > n:
        return None

    # Determine end of the beacon metadata block
    j = int(comment_line)
    block_end = comment_line
    while j <= n:
        raw = lines[j - 1].lstrip()
        if raw.startswith("#"):
            body = raw.lstrip("#").lstrip()
        else:
            body = raw
        if "]" in body:
            block_end = j
            break
        j += 1

    top: Optional[int] = None
    bottom: Optional[int] = None

    # ABOVE
    j = comment_line - 1
    while j >= 1:
        stripped = lines[j - 1].lstrip()
        if not stripped:
            j -= 1
            continue
        if stripped.startswith("#"):
            # Empty-body '#' lines are included in the span (no paragraph
            # separator semantics).
            if top is None:
                top = j
                bottom = j
            else:
                top = j
            j -= 1
            continue
        break

    # BELOW
    j = block_end + 1
    while j <= n:
        stripped = lines[j - 1].lstrip()
        if not stripped:
            j += 1
            continue
        if stripped.startswith("#"):
            if top is None:
                top = j
                bottom = j
            else:
                bottom = j
            j += 1
            continue
        break

    if top is None:
        return None
    if bottom is None:
        bottom = top
    return top, bottom


# @beacon[
#   id=auto-beacon@_comment_block_span_js-shrd,
#   role=_comment_block_span_js,
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _comment_block_span_js(
    lines: List[str], comment_line: int
) -> Tuple[int, int]:
    """Return (top, bottom) of the JS/TS comment block around a beacon.

    Module-level twin of ``_python_comment_block_span``. Walks above and
    below the beacon's @beacon[...] metadata block, collecting contiguous
    JS/TS comment lines (both '//' line comments and '/* ... */' block
    interiors). Blank lines between comments are skipped but do not
    terminate the walk. The walk terminates on the first non-comment,
    non-blank line.

    Uses the module-level nexus_map_codebase._build_js_comment_mask to
    identify comment lines uniformly (the same helper used by the
    Cartographer outline builders), so the snippet engine and the
    Workflowy CONTEXT COMMENTS slurp agree on what counts as a comment.

    Returns ``(top, bottom)`` always:
      - ``top``: line number of the topmost comment line in the
        contiguous comment block ABOVE the beacon's metadata block,
        or ``comment_line`` if no preceding comments exist.
      - ``bottom``: line number of the bottommost comment line in the
        contiguous comment block BELOW the beacon's metadata block,
        or the metadata block's closing ']' line if no following
        comments exist.

    Lifted to module level in May 2026 so it sits as a sibling of
    ``_python_comment_block_span`` and is available to any future caller
    that needs JS/TS comment-block detection (e.g. additional snippet
    inspection or debug tools).
    """
    n_lines = len(lines)

    # First, find the end of the @beacon[...] metadata block by
    # scanning forward from comment_line for the first ']'.
    j = comment_line
    block_end = comment_line
    while j <= n_lines:
        raw = lines[j - 1]
        if "]" in raw:
            block_end = j
            break
        j += 1

    # Build the JS comment mask once. We use the same shared helper as
    # the Cartographer outline builders so the snippet's notion of
    # 'what's a comment line' matches what shows up in Workflowy.
    comment_mask, _cleaned = nexus_map_codebase._build_js_comment_mask(lines)  # type: ignore[attr-defined]

    # ABOVE: walk upward from comment_line - 1 through contiguous
    # comment-or-blank lines.
    top = comment_line
    j = comment_line - 1
    while j >= 1:
        raw = lines[j - 1]
        stripped = raw.lstrip()
        if not stripped:
            j -= 1
            continue
        if comment_mask[j - 1]:
            top = j
            j -= 1
            continue
        break

    # BELOW: walk downward from block_end + 1 through contiguous
    # comment-or-blank lines.
    bottom = block_end
    j = block_end + 1
    while j <= n_lines:
        raw = lines[j - 1]
        stripped = raw.lstrip()
        if not stripped:
            j += 1
            continue
        if comment_mask[j - 1]:
            bottom = j
            j += 1
            continue
        break

    return top, bottom


# @beacon[
#   id=carto-js-ts@_python_snippet_for_beacon,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-span-beacon,ra-snippet-range-ast-beacon-py,ra-read-text-snippet,carto-fwd-source,
#   kind=span,
# ]
# Phase 3 JS/TS: Python beacon snippet template.
# Reference for a future JS/TS beacon helper that will return
# (start, end, lines, core_start, core_end, beacon_line) with the
# core region including both the @beacon[...] comment block and the
# associated JS/TS code span.
# @beacon[
#   id=auto-beacon@_python_snippet_for_beacon-xf1j,
#   role=_python_snippet_for_beacon,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _python_snippet_for_beacon(
    file_path: str,
    beacon_id: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int]:
    """Return (start_line, end_line, lines, core_start, core_end) for a beacon.

    • The **core region** `[core_start, core_end]` always includes:
        - The associated comment block around the @beacon[...] (if any), and
        - The relevant code span (AST body or span region).

    • The returned `[start_line, end_line]` expands that core region by
      `context` lines above and below, but never shrinks it.

    This matches the Cartographer note behavior: comments that are pulled into
    "CONTEXT COMMENTS (PYTHON)" for a beacon are also included in the core
    snippet, with any further `context` lines landing *outside* that block.
    """

    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    lines = _read_lines(file_path)

    # Parse AST outline once (for AST beacons) and beacon blocks once (for
    # both AST and SPAN beacons).
    try:
        outline_nodes = nexus_map_codebase.parse_file_outline(file_path)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse Python AST for {file_path}: {e}") from e

    try:
        beacons = nexus_map_codebase.parse_python_beacon_blocks(lines)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse Python beacon blocks in {file_path}: {e}") from e

    target = beacon_id.strip()

    # Helper: lookup comment_line for this beacon id (if present)
    # @beacon[
    #   id=auto-beacon@_python_snippet_for_beacon._comment_line_for_id-ic06,
    #   role=_python_snippet_for_beacon._comment_line_for_id,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _comment_line_for_id(bid: str) -> Optional[int]:
        bid = bid.strip()
        if not bid:
            return None
        for b in beacons:
            if (b.get("id") or "").strip() != bid:
                continue
            cl = b.get("comment_line")
            if isinstance(cl, int) and cl > 0:
                return cl
        return None

    n = len(lines)

    # 1) AST beacon path – decorate the AST node and include its body as core.
    node = _python_find_ast_node_for_beacon(outline_nodes, beacon_id)
    if node is not None:
        start_code = node.get("orig_lineno_start_unused")
        end_code = node.get("orig_lineno_end_unused")
        if isinstance(start_code, int) and isinstance(end_code, int) and start_code > 0 and end_code >= start_code:
            comment_line = _comment_line_for_id(target)
            core_start = start_code
            if comment_line is not None:
                span = _python_comment_block_span(lines, comment_line)
                if span is not None:
                    core_start = span[0]
                else:
                    core_start = comment_line
            core_end = end_code
            start = max(1, core_start - context)
            end = min(n, core_end + context)
            beacon_line = comment_line if comment_line is not None else start_code
            return start, end, lines, core_start, core_end, beacon_line

    # 2) SPAN beacons – use closing-delimiter span if present, otherwise
    #    single-beacon heuristic with anchor line.

    # First, see if there is a closing-delimiter pair for this id
    span = _python_find_closing_beacon_span(lines, beacons, target)
    if span is not None:
        inner_start, inner_end = span
        comment_line = _comment_line_for_id(target)
        if comment_line is not None:
            cb_span = _python_comment_block_span(lines, comment_line)
            if cb_span is not None:
                core_start = cb_span[0]
            else:
                core_start = comment_line
        else:
            core_start = inner_start
        core_end = inner_end
        start = max(1, core_start - context)
        end = min(n, core_end + context)
        beacon_line = comment_line if comment_line is not None else inner_start
        return start, end, lines, core_start, core_end, beacon_line

    # Otherwise, fall back to the original single-beacon heuristic
    chosen = None
    for b in beacons:
        if (b.get("id") or "").strip() == target:
            chosen = b
            break

    if not chosen:
        raise RuntimeError(f"Beacon id {beacon_id!r} not found in Python file {file_path!r}")

    comment_line = int(chosen.get("comment_line") or 1)

    # Anchor on next non-blank, non-comment, non-decorator line after block
    anchor = None
    j = comment_line
    # Advance until the end of the beacon block (first line containing ']')
    while j <= n:
        raw = lines[j - 1]
        stripped = raw.lstrip()
        body = stripped.lstrip("#").lstrip() if stripped.startswith("#") else stripped
        if "]" in body:
            j += 1
            break
        j += 1

    while j <= n:
        raw = lines[j - 1]
        stripped = raw.lstrip()
        if not stripped:
            j += 1
            continue
        if stripped.startswith("#") or stripped.startswith("@"):
            j += 1
            continue
        anchor = j
        break

    if anchor is None:
        anchor = comment_line

    # Core region: comment block (if any) plus the anchor line
    cb_span = _python_comment_block_span(lines, comment_line)
    if cb_span is not None:
        core_start = cb_span[0]
    else:
        core_start = comment_line
    core_end = anchor

    start = max(1, core_start - context)
    end = min(n, core_end + context)
    beacon_line = comment_line
    return start, end, lines, core_start, core_end, beacon_line


# @beacon[
#   id=auto-beacon@_js_ts_find_closing_beacon_span-9kja,
#   role=ƒ _js_ts_find_closing_beacon_span(lines: List[str], beacons: List[dict], target_id: str),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _js_ts_find_closing_beacon_span(
    lines: List[str],
    beacons: List[dict],
    target_id: str,
) -> Optional[Tuple[int, int]]:
    """Open/close span for JS/TS beacons with a matching id.

    This mirrors the Markdown helper: we use the beacon list to locate the
    opener for a given id, then scan the raw lines for a matching
    @beacon-close[...] block. We no longer support the legacy "two snippet-less
    beacons" pairing; the only supported forms are:

        // @beacon[ id=foo@123, ... ]
        ...
        // @beacon-close[ id=foo@123, ]

    or a single opener without a close, which falls back to the
    single-beacon heuristic in _js_ts_snippet_for_beacon.
    """
    tid = (target_id or "").strip()
    if not tid:
        return None

    # Find the opener in the parsed beacons to get its comment_line.
    open_b: Optional[dict] = None
    for b in beacons:
        bid = (b.get("id") or "").strip()
        if bid != tid:
            continue
        # We only care about snippet-less beacons for open/close semantics.
        if b.get("start_snippet") or b.get("end_snippet"):
            continue
        open_b = b
        break

    if not open_b:
        return None

    open_comment = int(open_b.get("comment_line") or 1)

    # @beacon[
    #   id=auto-beacon@_js_ts_find_closing_beacon_span._block_end_lineno-r20w,
    #   role=_js_ts_find_closing_beacon_span._block_end_lineno,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _block_end_lineno(comment_line: int) -> int:
        j = max(1, int(comment_line))
        n = len(lines)
        while j <= n:
            raw = lines[j - 1]
            if "]" in raw:
                return j
            j += 1
        return int(comment_line) or 1

    open_end = _block_end_lineno(open_comment)
    n = len(lines)

    # Scan forward for a @beacon-close[...] block with matching id.
    j = open_end + 1
    while j <= n:
        raw = lines[j - 1]
        if "@beacon-close[" not in raw:
            j += 1
            continue

        # Collect full close block
        block_lines: List[str] = [raw]
        close_comment = j
        k = j + 1
        while k <= n:
            raw2 = lines[k - 1]
            block_lines.append(raw2)
            if "]" in raw2:
                break
            k += 1

        # Parse fields to get id
        fields: Dict[str, str] = {}
        inner = block_lines[1:-1] if len(block_lines) >= 2 else []
        for raw_line in inner:
            text = raw_line.strip()
            text = text.lstrip("/").lstrip("*").lstrip()
            # Drop trailing ',' or '],' or ']'
            while text and text[-1] in ",]":
                text = text[:-1].rstrip()
            if not text or "=" not in text:
                continue
            key, val = text.split("=", 1)
            key = key.strip()
            val = val.strip()
            if (val.startswith("\"") and val.endswith("\"")) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            fields[key] = val

        close_id = (fields.get("id") or "").strip()
        if close_id != tid:
            j += 1
            continue

        content_start = open_end + 1
        content_end = close_comment - 1
        if content_start > content_end:
            return None
        return content_start, content_end

    return None


# @beacon[
#   id=carto-js-ts@_js_ts_find_ast_node_for_beacon,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-ast-beacon-js-ts,carto-fwd-source,
#   kind=span,
# ]
# Phase 3 JS/TS: JS/TS AST node finder for beacons.
# Searches recursively through the outline tree for AST nodes with matching beacon IDs.
# @beacon[
#   id=auto-beacon@_js_ts_find_ast_node_for_beacon-zowk,
#   role=ƒ _js_ts_find_ast_node_for_beacon(outline_nodes: List[dict], beacon_id: str),
#   slice_labels=test-beacon,carto-fwd-source,
#   kind=ast,
# ]
def _js_ts_find_ast_node_for_beacon(
    outline_nodes: List[dict],
    beacon_id: str,
) -> Optional[dict]:
    """Find AST node decorated by this beacon ID (JS/TS version).
    
    Searches recursively through the outline tree for a node whose note
    contains the beacon metadata block with matching id.
    """
    # @beacon[
    #   id=auto-beacon@_js_ts_find_ast_node_for_beacon._iter_nodes-y8vz,
    #   role=_js_ts_find_ast_node_for_beacon._iter_nodes,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _iter_nodes(nodes: List[dict]) -> Iterable[dict]:
        for node in nodes or []:
            if isinstance(node, dict):
                yield node
                for ch in node.get("children") or []:
                    if isinstance(ch, dict):
                        yield from _iter_nodes([ch])
    
    target = beacon_id.strip()
    for node in _iter_nodes(outline_nodes):
        note = node.get("note") or ""
        if not isinstance(note, str):
            continue
        # Look for beacon metadata in note
        if "BEACON (JS/TS AST)" not in note:
            continue
        # Parse id from note
        for line in note.splitlines():
            stripped = line.strip()
            if stripped.startswith("id:"):
                found_id = stripped.split(":", 1)[1].strip()
                if found_id == target:
                    return node
    return None


# @beacon[
#   id=carto-js-ts@_js_ts_snippet_for_beacon,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-span-beacon,ra-snippet-range-ast-beacon-js-ts,ra-read-text-snippet,carto-fwd-source,
#   kind=span,
# ]
# Phase 3 JS/TS: JS/TS beacon snippet helper.
# Returns (start, end, lines, core_start, core_end, beacon_line) for a JS/TS beacon.
# @beacon[
#   id=auto-beacon@_js_ts_snippet_for_beacon-8x4f,
#   role=_js_ts_snippet_for_beacon,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _js_ts_snippet_for_beacon(
    file_path: str,
    beacon_id: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int]:
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    lines = _read_lines(file_path)
    n = len(lines)

    # Parse AST outline once (for AST beacons) and beacon blocks once (for
    # both AST and SPAN beacons).
    try:
        outline_nodes = nexus_map_codebase.parse_js_ts_outline(file_path)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse JS/TS AST for {file_path}: {e}") from e

    try:
        beacons = nexus_map_codebase.parse_js_beacon_blocks(lines)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse JS/TS beacon blocks in {file_path}: {e}") from e

    target = beacon_id.strip()

    # Helper: lookup comment_line for this beacon id (if present)
    # @beacon[
    #   id=auto-beacon@_js_ts_snippet_for_beacon._comment_line_for_id-xhje,
    #   role=_js_ts_snippet_for_beacon._comment_line_for_id,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _comment_line_for_id(bid: str) -> Optional[int]:
        bid = bid.strip()
        if not bid:
            return None
        for b in beacons:
            if (b.get("id") or "").strip() != bid:
                continue
            cl = b.get("comment_line")
            if isinstance(cl, int) and cl > 0:
                return cl
        return None

    # _comment_block_span_js is module-level (lifted as a sibling of
    # _python_comment_block_span). The three call sites below reference it
    # via module scope.

    # 1) AST beacon path – decorate the AST node and include its body as core.
    node = _js_ts_find_ast_node_for_beacon(outline_nodes, beacon_id)
    if node is not None:
        start_code = node.get("orig_lineno_start_unused")
        end_code = node.get("orig_lineno_end_unused")
        if isinstance(start_code, int) and isinstance(end_code, int) and start_code > 0 and end_code >= start_code:
            comment_line = _comment_line_for_id(target)
            core_start = start_code
            if comment_line is not None:
                span = _comment_block_span_js(lines, comment_line)
                if span is not None:
                    core_start = span[0]
                else:
                    core_start = comment_line
            core_end = end_code
            start = max(1, core_start - context)
            end = min(n, core_end + context)
            beacon_line = comment_line if comment_line is not None else start_code
            return start, end, lines, core_start, core_end, beacon_line

    # 2) SPAN beacons – use closing-delimiter span if present, otherwise
    #    single-beacon heuristic with anchor line.

    # First, see if there is a closing-delimiter pair for this id
    span = _js_ts_find_closing_beacon_span(lines, beacons, target)
    if span is not None:
        content_start, content_end = span
        comment_line = _comment_line_for_id(target)
        if comment_line is not None:
            cb_span = _comment_block_span_js(lines, comment_line)
            if cb_span is not None:
                core_start = cb_span[0]
            else:
                core_start = comment_line
        else:
            core_start = content_start
        core_end = content_end
        start = max(1, core_start - context)
        end = min(n, core_end + context)
        beacon_line = comment_line if comment_line is not None else content_start
        return start, end, lines, core_start, core_end, beacon_line

    # Otherwise, fall back to the original single-beacon heuristic
    chosen: Optional[dict] = None
    for b in beacons:
        if (b.get("id") or "").strip() == target:
            chosen = b
            break

    if not chosen:
        raise RuntimeError(f"Beacon id {beacon_id!r} not found in JS/TS file {file_path!r}")

    comment_line = int(chosen.get("comment_line") or 1)
    cb_start, cb_end = _comment_block_span_js(lines, comment_line)

    # Anchor on next non-blank, non-comment line after the beacon block
    anchor = None
    j = cb_end + 1
    while j <= n:
        raw = lines[j - 1]
        stripped = raw.lstrip()
        if not stripped:
            j += 1
            continue
        if stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*") or stripped.startswith("*/"):
            j += 1
            continue
        anchor = j
        break

    if anchor is None:
        anchor = comment_line

    # Core region: comment block (if any) plus the anchor line
    core_start = cb_start
    core_end = anchor
    start = max(1, core_start - context)
    end = min(n, core_end + context)
    beacon_line = comment_line
    return start, end, lines, core_start, core_end, beacon_line


# ---------------------------------------------------------------------------
# Markdown beacon snippet extraction
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@_markdown_find_closing_beacon_span-r36i,
#   role=ƒ _markdown_find_closing_beacon_span(lines: List[str], beacons: List[dict], target_id: str),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-markdown,
#   kind=ast,
# ]
def _markdown_find_closing_beacon_span(
    lines: List[str],
    beacons: List[dict],
    target_id: str,
) -> Optional[Tuple[int, int]]:
    """Closing-delimiter span for Markdown beacons with matching id.

    Similar semantics as the Python helper but adapted to HTML comments:
    - We look for the first two snippet-less beacons with the given id.
    - The opener's block is assumed to end at the first line containing ']'
      in its @beacon[...] comment block.
    - The closer's `comment_line` marks the start of the closing block; the
      content span ends just before that line.
    """

    # @beacon[
    #   id=auto-beacon@_markdown_find_closing_beacon_span._block_end_lineno-iz8g,
    #   role=_markdown_find_closing_beacon_span._block_end_lineno,
    #   slice_labels=carto-fwd-markdown,
    #   kind=ast,
    # ]
    def _block_end_lineno(comment_line: int) -> int:
        j = max(1, int(comment_line))
        n = len(lines)
        while j <= n:
            raw = lines[j - 1]
            if "]" in raw:
                return j
            j += 1
        return int(comment_line) or 1

    tid = target_id.strip()
    if not tid:
        return None

    # Find the first snippet-less opener for this id in the parsed beacons.
    open_b: Optional[dict] = None
    for b in beacons:
        bid = (b.get("id") or "").strip()
        if bid != tid:
            continue
        if b.get("start_snippet") or b.get("end_snippet"):
            continue
        open_b = b
        break

    if not open_b:
        return None

    open_comment = int(open_b.get("comment_line") or 1)
    open_end = _block_end_lineno(open_comment)
    n = len(lines)

    # Scan forward for a @beacon-close[...] block with matching id.
    j = open_end + 1
    while j <= n:
        raw = lines[j - 1]
        if "@beacon-close[" not in raw:
            j += 1
            continue

        # Collect full close block
        block_lines: List[str] = [raw]
        close_comment = j
        k = j + 1
        while k <= n:
            raw2 = lines[k - 1]
            block_lines.append(raw2)
            if "]" in raw2:
                break
            k += 1

        # Parse fields to get id
        fields: Dict[str, str] = {}
        inner = block_lines[1:-1] if len(block_lines) >= 2 else []
        for raw_line in inner:
            text = raw_line.strip()
            # Strip leading SQL comment prefix if present
            if text.startswith("--"):
                text = text[2:].lstrip()
            if not text or text.startswith("@beacon-close"):
                continue
            if text.startswith("<!--") or text.startswith("-->"):
                continue
            while text and text[-1] in ",]":
                text = text[:-1].rstrip()
            if not text or "=" not in text:
                continue
            key, val = text.split("=", 1)
            key = key.strip()
            val = val.strip()
            if (val.startswith("\"") and val.endswith("\"")) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            fields[key] = val

        close_id = (fields.get("id") or "").strip()
        if close_id == tid:
            core_lo = open_end + 1
            core_hi = close_comment - 1
            if core_lo <= core_hi:
                return core_lo, core_hi

        j = k + 1

    return None


# @beacon[
#   id=auto-beacon@_markdown_comment_block_span-y6pq,
#   role=ƒ _markdown_comment_block_span(lines: List[str], comment_line: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-markdown,
#   kind=ast,
# ]
def _markdown_comment_block_span(
    lines: List[str],
    comment_line: int,
) -> Optional[Tuple[int, int]]:
    """Return (top, bottom) of the Markdown HTML-comment block around a beacon.

    Mirrors nexus_map_codebase._extract_markdown_beacon_context but returns
    line indices instead of comment text.
    """

    n = len(lines)
    if comment_line <= 0 or comment_line > n:
        return None

    # Determine end of the beacon metadata block (first line containing ']')
    j = int(comment_line)
    block_end = comment_line
    while j <= n:
        raw = lines[j - 1]
        if "]" in raw:
            block_end = j
            break
        j += 1

    top: Optional[int] = None
    bottom: Optional[int] = None

    # ABOVE
    j = comment_line - 1
    while j >= 1:
        stripped = lines[j - 1].strip()
        if not stripped:
            j -= 1
            continue
        if stripped.startswith("<!--") and "@beacon[" not in stripped:
            if top is None:
                top = j
                bottom = j
            else:
                top = j
            j -= 1
            continue
        break

    # BELOW
    j = block_end + 1
    while j <= n:
        stripped = lines[j - 1].strip()
        if not stripped:
            j += 1
            continue
        if stripped.startswith("<!--") and "@beacon[" not in stripped:
            if top is None:
                top = j
                bottom = j
            else:
                bottom = j
            j += 1
            continue
        break

    if top is None:
        return None
    if bottom is None:
        bottom = top
    return top, bottom


# @beacon[
#   id=auto-beacon@_markdown_snippet_for_beacon-1whb,
#   role=ƒ _markdown_snippet_for_beacon(file_path: str, beacon_id: str, context: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-snippet-range-ast-beacon-md,ra-read-text-snippet,carto-fwd-markdown,
#   kind=ast,
# ]
def _markdown_snippet_for_beacon(
    file_path: str,
    beacon_id: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int]:
    """Return (start_line, end_line, lines, core_start, core_end) for a beacon.

    Uses nexus_map_codebase.parse_markdown_beacon_blocks(), which already
    computes span_lineno_start/span_lineno_end for kind=span beacons. The
    core region is expanded to include the nearby HTML comment block that
    serves as beacon context, so those comments are never dropped even when
    `context` is small.
    """

    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    lines = _read_lines(file_path)

    try:
        beacons = nexus_map_codebase.parse_markdown_beacon_blocks(lines)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse Markdown beacon blocks in {file_path}: {e}") from e

    target = beacon_id.strip()
    n = len(lines)

    # @beacon[
    #   id=auto-beacon@_markdown_snippet_for_beacon._comment_line_for_id-batl,
    #   role=_markdown_snippet_for_beacon._comment_line_for_id,
    #   slice_labels=carto-fwd-markdown,
    #   kind=ast,
    # ]
    def _comment_line_for_id(bid: str) -> Optional[int]:
        bid = bid.strip()
        if not bid:
            return None
        for b in beacons:
            if (b.get("id") or "").strip() != bid:
                continue
            cl = b.get("comment_line")
            if isinstance(cl, int) and cl > 0:
                return cl
        return None

    # First, try closing-delimiter pairing for snippet-less beacons
    span = _markdown_find_closing_beacon_span(lines, beacons, target)
    if span is not None:
        inner_start, inner_end = span
        comment_line = _comment_line_for_id(target)
        if comment_line is not None:
            cb_span = _markdown_comment_block_span(lines, comment_line)
            if cb_span is not None:
                core_start = cb_span[0]
            else:
                core_start = comment_line
        else:
            core_start = inner_start
        core_end = inner_end
        start = max(1, core_start - context)
        end = min(n, core_end + context)
        beacon_line = comment_line if comment_line is not None else inner_start
        return start, end, lines, core_start, core_end, beacon_line

    # No closing tag: fall back to single-beacon semantics.
    # Core span is all lines from the opening beacon comment block down to
    # just before the next Markdown heading at ANY level.
    chosen = None
    for b in beacons:
        if (b.get("id") or "").strip() == target:
            chosen = b
            break

    if not chosen:
        raise RuntimeError(f"Beacon id {beacon_id!r} not found in Markdown file {file_path!r}")

    comment_line = int(chosen.get("comment_line") or 1)

    # Find end of the beacon block (first line containing ']')
    j = comment_line
    block_end = comment_line
    while j <= n:
        raw = lines[j - 1]
        if "]" in raw:
            block_end = j
            break
        j += 1

    # Next heading at ANY level after the beacon block
    next_header: int | None = None
    import re as _re_md_beacon

    for j in range(block_end + 1, n + 1):
        stripped = lines[j - 1].strip()
        # Heading: one or more '#' characters followed by a space
        if _re_md_beacon.match(r"^#{1,32}\s", stripped):
            next_header = j
            break

    core_start = comment_line
    core_end = next_header - 1 if next_header is not None else n
    if core_end < core_start:
        core_end = core_start

    start = max(1, core_start - context)
    end = min(n, core_end + context)
    beacon_line = comment_line
    return start, end, lines, core_start, core_end, beacon_line


# ---------------------------------------------------------------------------
# YAML beacon snippet extraction
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@_yaml_comment_block_span-1whb,
#   role=ƒ _yaml_comment_block_span(lines: List[str], comment_line: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-snippet-range-ast-beacon-yaml,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _yaml_comment_block_span(
    lines: List[str],
    comment_line: int,
) -> Optional[Tuple[int, int]]:
    """Return (top, bottom) of the YAML '#' comment block around a beacon."""

    n = len(lines)
    if comment_line <= 0 or comment_line > n:
        return None

    # Determine end of the beacon metadata block (first line containing ']')
    j = int(comment_line)
    block_end = comment_line
    while j <= n:
        raw = lines[j - 1].lstrip()
        if raw.startswith("#"):
            body = raw.lstrip("#").lstrip()
        else:
            body = raw
        if "]" in body:
            block_end = j
            break
        j += 1

    top: Optional[int] = None
    bottom: Optional[int] = None

    # ABOVE
    j = comment_line - 1
    while j >= 1:
        raw = lines[j - 1].lstrip()
        if not raw:
            j -= 1
            continue
        if raw.startswith("#") and "@beacon" not in raw:
            if top is None:
                top = j
                bottom = j
            else:
                top = j
            j -= 1
            continue
        break

    # BELOW
    j = block_end + 1
    while j <= n:
        raw = lines[j - 1].lstrip()
        if not raw:
            j += 1
            continue
        if raw.startswith("#") and "@beacon" not in raw:
            if top is None:
                top = j
                bottom = j
            else:
                bottom = j
            j += 1
            continue
        break

    if top is None:
        return None
    if bottom is None:
        bottom = top
    return top, bottom


# @beacon[
#   id=auto-beacon@_yaml_snippet_for_beacon-1whb,
#   role=ƒ _yaml_snippet_for_beacon(file_path: str, beacon_id: str, context: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-snippet-range-ast-beacon-yaml,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _yaml_snippet_for_beacon(
    file_path: str,
    beacon_id: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int]:
    """Return (start_line, end_line, lines, core_start, core_end, beacon_line) for a YAML beacon."""

    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    lines = _read_lines(file_path)

    try:
        beacons = nexus_map_codebase.parse_yaml_beacon_blocks(lines)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse YAML beacon blocks in {file_path}: {e}") from e

    target = beacon_id.strip()
    n = len(lines)

    # @beacon[
    #   id=auto-beacon@_yaml_snippet_for_beacon._comment_line_for_id-5jxp,
    #   role=ƒ _comment_line_for_id(bid: str),
    #   slice_labels=test-beacon,carto-fwd-source,
    #   kind=ast,
    # ]
    def _comment_line_for_id(bid: str) -> Optional[int]:
        bid = bid.strip()
        if not bid:
            return None
        for b in beacons:
            if (b.get("id") or "").strip() != bid:
                continue
            cl = b.get("comment_line")
            if isinstance(cl, int) and cl > 0:
                return cl
        return None

    # Locate the primary beacon entry (required for all paths)
    chosen: Optional[dict] = None
    for b in beacons:
        if (b.get("id") or "").strip() == target:
            chosen = b
            break

    if not chosen:
        raise RuntimeError(f"Beacon id {beacon_id!r} not found in YAML file {file_path!r}")

    # Prefer Cartographer-driven span semantics when available (span_lineno_* on beacon)
    span_start = chosen.get("span_lineno_start")
    span_end = chosen.get("span_lineno_end")
    span: Optional[Tuple[int, int]] = None
    if isinstance(span_start, int) and isinstance(span_end, int):
        span = (span_start, span_end)

    if span is not None:
        inner_start, inner_end = span
        comment_line = _comment_line_for_id(target)
        if comment_line is not None:
            cb_span = _yaml_comment_block_span(lines, comment_line)
            if cb_span is not None:
                core_start = cb_span[0]
            else:
                core_start = comment_line
        else:
            core_start = inner_start
        core_end = inner_end
        start = max(1, core_start - context)
        end = min(n, core_end + context)
        beacon_line = comment_line if comment_line is not None else inner_start
        return start, end, lines, core_start, core_end, beacon_line

    # No span metadata: default to symmetric context around the opening beacon line
    comment_line = int(chosen.get("comment_line") or 1)
    core_start = comment_line
    core_end = comment_line
    start = max(1, comment_line - context)
    end = min(n, comment_line + context)
    beacon_line = comment_line
    return start, end, lines, core_start, core_end, beacon_line


# ---------------------------------------------------------------------------
# SQL beacon snippet extraction
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@_sql_find_closing_beacon_span-1obv,
#   role=ƒ _sql_find_closing_beacon_span(lines: List[str], beacons: List[dict], target_id: str),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _sql_find_closing_beacon_span(
    lines: List[str],
    beacons: List[dict],
    target_id: str,
) -> Optional[Tuple[int, int]]:
    """Closing-delimiter span for SQL beacons with matching id.

    The semantics mirror the Python/Markdown helpers but adapted to `--` comments.
    """

    # @beacon[
    #   id=auto-beacon@_sql_find_closing_beacon_span._block_end_lineno-iezp,
    #   role=_sql_find_closing_beacon_span._block_end_lineno,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _block_end_lineno(comment_line: int) -> int:
        j = max(1, int(comment_line))
        n = len(lines)
        while j <= n:
            raw = lines[j - 1].lstrip()
            if raw.startswith("--"):
                body = raw.lstrip("-").lstrip()
            else:
                body = raw
            if "]" in body:
                return j
            j += 1
        return int(comment_line) or 1

    tid = target_id.strip()
    if not tid:
        return None

    # Find the first snippet-less opener for this id in the parsed beacons.
    open_b: Optional[dict] = None
    for b in beacons:
        bid = (b.get("id") or "").strip()
        if bid != tid:
            continue
        if b.get("start_snippet") or b.get("end_snippet"):
            continue
        open_b = b
        break

    if not open_b:
        return None

    open_comment = int(open_b.get("comment_line") or 1)
    open_end = _block_end_lineno(open_comment)
    n = len(lines)

    # Scan forward for a @beacon-close[...] block with matching id.
    j = open_end + 1
    while j <= n:
        raw = lines[j - 1]
        if "@beacon-close[" not in raw:
            j += 1
            continue

        # Collect full close block
        block_lines: List[str] = [raw]
        close_comment = j
        k = j + 1
        while k <= n:
            raw2 = lines[k - 1]
            block_lines.append(raw2)
            if "]" in raw2:
                break
            k += 1

        # Parse fields to get id
        fields: Dict[str, str] = {}
        inner = block_lines[1:-1] if len(block_lines) >= 2 else []
        for raw_line in inner:
            text = raw_line.strip()
            # Strip leading SQL comment prefix if present
            if text.startswith("--"):
                text = text[2:].lstrip()
            if not text or text.startswith("@beacon-close"):
                continue
            if text.startswith("<!--") or text.startswith("-->"):
                continue
            while text and text[-1] in ",]":
                text = text[:-1].rstrip()
            if not text or "=" not in text:
                continue
            key, val = text.split("=", 1)
            key = key.strip()
            val = val.strip()
            if (val.startswith("\"") and val.endswith("\"")) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            fields[key] = val

        close_id = (fields.get("id") or "").strip()
        if close_id == tid:
            core_lo = open_end + 1
            core_hi = close_comment - 1
            if core_lo <= core_hi:
                return core_lo, core_hi

        j = k + 1

    return None


# @beacon[
#   id=auto-beacon@_sql_comment_block_span-mrwt,
#   role=ƒ _sql_comment_block_span(lines: List[str], comment_line: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _sql_comment_block_span(
    lines: List[str],
    comment_line: int,
) -> Optional[Tuple[int, int]]:
    """Return (top, bottom) of the SQL `--` comment block around a beacon."""

    n = len(lines)
    if comment_line <= 0 or comment_line > n:
        return None

    # Determine end of the beacon metadata block (first line containing ']')
    j = int(comment_line)
    block_end = comment_line
    while j <= n:
        raw = lines[j - 1].lstrip()
        if raw.startswith("--"):
            body = raw.lstrip("-").lstrip()
        else:
            body = raw
        if "]" in body:
            block_end = j
            break
        j += 1

    top: Optional[int] = None
    bottom: Optional[int] = None

    # ABOVE
    j = comment_line - 1
    while j >= 1:
        raw = lines[j - 1].lstrip()
        if not raw:
            j -= 1
            continue
        if raw.startswith("--") and "@beacon" not in raw:
            if top is None:
                top = j
                bottom = j
            else:
                top = j
            j -= 1
            continue
        break

    # BELOW
    j = block_end + 1
    while j <= n:
        raw = lines[j - 1].lstrip()
        if not raw:
            j += 1
            continue
        if raw.startswith("--") and "@beacon" not in raw:
            if top is None:
                top = j
                bottom = j
            else:
                bottom = j
            j += 1
            continue
        break

    if top is None:
        return None
    if bottom is None:
        bottom = top
    return top, bottom


# @beacon[
#   id=auto-beacon@_sql_snippet_for_beacon-7pxi,
#   role=ƒ _sql_snippet_for_beacon(file_path: str, beacon_id: str, context: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _sql_snippet_for_beacon(
    file_path: str,
    beacon_id: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int]:
    """Return (start_line, end_line, lines, core_start, core_end) for a SQL beacon.

    Preferred path (v2):
      - Use Cartographer's _sql_compute_span (if available) to compute the inner
        span between paired beacons.
      - Treat the comment block around the beacon as part of the core region.
    Fallback path (legacy v1):
      - Use _sql_find_closing_beacon_span with the same semantics as before when
        Cartographer has not yet been upgraded.
    """

    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_code_snippet could not be imported")

    lines = _read_lines(file_path)

    try:
        beacons = nexus_map_codebase.parse_sql_beacon_blocks(lines)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse SQL beacon blocks in {file_path}: {e}") from e

    target = beacon_id.strip()
    n = len(lines)

    # @beacon[
    #   id=auto-beacon@_sql_snippet_for_beacon._comment_line_for_id-w483,
    #   role=_sql_snippet_for_beacon._comment_line_for_id,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _comment_line_for_id(bid: str) -> Optional[int]:
        bid = bid.strip()
        if not bid:
            return None
        for b in beacons:
            if (b.get("id") or "").strip() != bid:
                continue
            cl = b.get("comment_line")
            if isinstance(cl, int) and cl > 0:
                return cl
        return None

    # Locate the primary beacon entry (required for all paths)
    chosen: Optional[dict] = None
    for b in beacons:
        if (b.get("id") or "").strip() == target:
            chosen = b
            break

    if not chosen:
        raise RuntimeError(f"Beacon id {beacon_id!r} not found in SQL file {file_path!r}")

    # First, prefer Cartographer-driven span semantics when available
    span: Optional[Tuple[int, int]] = None
    compute_span = getattr(nexus_map_codebase, "_sql_compute_span", None)
    if callable(compute_span):  # type: ignore[truthy-function]
        try:
            span = compute_span(lines, beacons, chosen)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            span = None

    # Fallback: legacy closing-delimiter pairing
    if span is None:
        span = _sql_find_closing_beacon_span(lines, beacons, target)

    if span is not None:
        inner_start, inner_end = span
        comment_line = _comment_line_for_id(target)
        if comment_line is not None:
            cb_span = _sql_comment_block_span(lines, comment_line)
            if cb_span is not None:
                core_start = cb_span[0]
            else:
                core_start = comment_line
        else:
            core_start = inner_start
        core_end = inner_end
        start = max(1, core_start - context)
        end = min(n, core_end + context)
        beacon_line = comment_line if comment_line is not None else inner_start
        return start, end, lines, core_start, core_end, beacon_line

    # No closing delimiter span: default to symmetric context around the
    # opening beacon comment line (context lines above and below).
    comment_line = int(chosen.get("comment_line") or 1)
    core_start = comment_line
    core_end = comment_line
    start = max(1, comment_line - context)
    end = min(n, comment_line + context)
    beacon_line = comment_line
    return start, end, lines, core_start, core_end, beacon_line

# ---------------------------------------------------------------------------
# Public CLI: beacon snippet extraction (print helper)
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@_print_snippet-84nz,
#   role=_print_snippet,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _print_snippet(
    file_path: str,
    beacon_id: str,
    start: int,
    end: int,
    lines: List[str],
) -> None:
    rel = os.path.relpath(file_path, start=os.getcwd())
    print(f"File: {file_path} ({rel})")
    print(f"Beacon id: {beacon_id}")
    print(f"Lines: {start}–{end}\n")
    print("```")
    for lineno in range(start, end + 1):
        if 1 <= lineno <= len(lines):
            print(f"{lineno:5d}: {lines[lineno - 1]}")
    print("```")


# ---------------------------------------------------------------------------
# Shell beacon snippet extraction
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@_sh_find_closing_beacon_span-4gfg,
#   role=ƒ _sh_find_closing_beacon_span(lines: List[str], beacons: List[dict], target_id: str),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _sh_find_closing_beacon_span(
    lines: List[str],
    beacons: List[dict],
    target_id: str,
) -> Optional[Tuple[int, int]]:
    """Closing-delimiter span for shell beacons with matching id.

    Uses '#' comment syntax, mirrors the Python/SQL pattern.
    """

    # @beacon[
    #   id=auto-beacon@_sh_find_closing_beacon_span._block_end_lineno-reih,
    #   role=_sh_find_closing_beacon_span._block_end_lineno,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _block_end_lineno(comment_line: int) -> int:
        j = max(1, int(comment_line))
        n = len(lines)
        while j <= n:
            raw = lines[j - 1].lstrip()
            if raw.startswith("#"):
                body = raw.lstrip("#").lstrip()
            else:
                body = raw
            if "]" in body:
                return j
            j += 1
        return int(comment_line) or 1

    tid = target_id.strip()
    if not tid:
        return None

    open_b: Optional[dict] = None
    for b in beacons:
        bid = (b.get("id") or "").strip()
        if bid != tid:
            continue
        if b.get("start_snippet") or b.get("end_snippet"):
            continue
        open_b = b
        break

    if not open_b:
        return None

    open_comment = int(open_b.get("comment_line") or 1)
    open_end = _block_end_lineno(open_comment)
    n = len(lines)

    # Scan forward for @beacon-close[...]
    j = open_end + 1
    while j <= n:
        raw = lines[j - 1].lstrip()
        if raw.startswith("#"):
            body = raw.lstrip("#").lstrip()
        else:
            body = raw

        if "@beacon-close[" not in body:
            j += 1
            continue

        block_lines: List[str] = [body]
        close_comment = j
        k = j + 1
        while k <= n:
            raw2 = lines[k - 1].lstrip()
            if raw2.startswith("#"):
                body2 = raw2.lstrip("#").lstrip()
            else:
                body2 = raw2
            block_lines.append(body2)
            if "]" in body2:
                break
            k += 1

        fields: Dict[str, str] = {}
        inner = block_lines[1:-1] if len(block_lines) >= 2 else []
        for raw_line in inner:
            text = raw_line.strip()
            if not text or text.startswith("@beacon-close"):
                continue
            while text and text[-1] in ",]":
                text = text[:-1].rstrip()
            if not text or "=" not in text:
                continue
            key, val = text.split("=", 1)
            key = key.strip()
            val = val.strip()
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            fields[key] = val

        close_id = (fields.get("id") or "").strip()
        if close_id == tid:
            core_lo = open_end + 1
            core_hi = close_comment - 1
            if core_lo <= core_hi:
                return core_lo, core_hi

        j = k + 1

    return None


# @beacon[
#   id=auto-beacon@_sh_comment_block_span-bul0,
#   role=ƒ _sh_comment_block_span(lines: List[str], comment_line: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _sh_comment_block_span(
    lines: List[str],
    comment_line: int,
) -> Optional[Tuple[int, int]]:
    """Return (top, bottom) of the shell '#' comment block around a beacon."""

    n = len(lines)
    if comment_line <= 0 or comment_line > n:
        return None

    # Determine end of the beacon metadata block (first line containing ']')
    j = int(comment_line)
    block_end = comment_line
    while j <= n:
        raw = lines[j - 1].lstrip()
        if raw.startswith("#"):
            body = raw.lstrip("#").lstrip()
        else:
            body = raw
        if "]" in body:
            block_end = j
            break
        j += 1

    top: Optional[int] = None
    bottom: Optional[int] = None

    # ABOVE
    j = comment_line - 1
    while j >= 1:
        raw = lines[j - 1].lstrip()
        if not raw:
            j -= 1
            continue
        if raw.startswith("#") and "@beacon" not in raw:
            if top is None:
                top = j
                bottom = j
            else:
                top = j
            j -= 1
            continue
        break

    # BELOW
    j = block_end + 1
    while j <= n:
        raw = lines[j - 1].lstrip()
        if not raw:
            j += 1
            continue
        if raw.startswith("#") and "@beacon" not in raw:
            if top is None:
                top = j
                bottom = j
            else:
                bottom = j
            j += 1
            continue
        break

    if top is None:
        return None
    if bottom is None:
        bottom = top
    return top, bottom


# @beacon[
#   id=auto-beacon@_sh_snippet_for_beacon-vegx,
#   role=ƒ _sh_snippet_for_beacon(file_path: str, beacon_id: str, context: int),
#   slice_labels=ra-snippet-range-span-beacon,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def _sh_snippet_for_beacon(
    file_path: str,
    beacon_id: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int]:
    """Return (start_line, end_line, lines, core_start, core_end) for a shell beacon.

    Shell uses '#' comments (like Python), but has no AST.
    We only support span-style beacons.
    """

    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_code_snippet could not be imported")

    lines = _read_lines(file_path)

    try:
        beacons = nexus_map_codebase.parse_sh_beacon_blocks(lines)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse shell beacon blocks in {file_path}: {e}") from e

    target = beacon_id.strip()
    n = len(lines)

    # @beacon[
    #   id=auto-beacon@_sh_snippet_for_beacon._comment_line_for_id-d9od,
    #   role=_sh_snippet_for_beacon._comment_line_for_id,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _comment_line_for_id(bid: str) -> Optional[int]:
        bid = bid.strip()
        if not bid:
            return None
        for b in beacons:
            if (b.get("id") or "").strip() != bid:
                continue
            cl = b.get("comment_line")
            if isinstance(cl, int) and cl > 0:
                return cl
        return None

    # Locate the primary beacon entry (required for all paths)
    chosen: Optional[dict] = None
    for b in beacons:
        if (b.get("id") or "").strip() == target:
            chosen = b
            break

    if not chosen:
        raise RuntimeError(f"Beacon id {beacon_id!r} not found in shell file {file_path!r}")

    # First, prefer Cartographer-driven span semantics when available
    span: Optional[Tuple[int, int]] = None
    compute_span = getattr(nexus_map_codebase, "_sh_compute_span", None)
    if callable(compute_span):  # type: ignore[truthy-function]
        try:
            span = compute_span(lines, beacons, chosen)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            span = None

    # Fallback: legacy closing-delimiter pairing
    if span is None:
        span = _sh_find_closing_beacon_span(lines, beacons, target)

    if span is not None:
        inner_start, inner_end = span
        comment_line = _comment_line_for_id(target)
        if comment_line is not None:
            cb_span = _sh_comment_block_span(lines, comment_line)
            if cb_span is not None:
                core_start = cb_span[0]
            else:
                core_start = comment_line
        else:
            core_start = inner_start
        core_end = inner_end
        start = max(1, core_start - context)
        end = min(n, core_end + context)
        beacon_line = comment_line if comment_line is not None else inner_start
        return start, end, lines, core_start, core_end, beacon_line

# @beacon[
#   id=carto-js-ts@get_snippet_for_ast_qualname,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-ast-py,f9-f12-handlers,ra-read-text-snippet,carto-fwd-source,
#   kind=span,
# ]
# Phase 3 JS/TS: AST-qualname snippet template.
# Reference for a future get_snippet_for_ast_qualname_js_ts(...)
# that will locate JS/TS AST nodes by Tree-sitter ast_qualname and
# return snippets with the same (start,end,core,beacon_line,metadata)
# contract.
# @beacon[
#   id=auto-beacon@get_snippet_for_ast_qualname-an1g,
#   role=get_snippet_for_ast_qualname,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def get_snippet_for_ast_qualname(
    file_path: str,
    ast_qualname: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    """Resolve snippet for a Python AST node identified by its ast_qualname.

    This is the primary resolution path for non-beacon Python AST nodes.

    Contract:
    - If exactly one AST node in the outline has `ast_qualname == ast_qualname`,
      return a snippet spanning its [start,end] lines with the usual context
      padding.
    - If zero or multiple matches, raise RuntimeError to signal an error to
      the caller (MCP tool should surface this, not silently guess).
    """
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    ast_qualname = (ast_qualname or "").strip()
    if not ast_qualname:
        raise RuntimeError("Empty ast_qualname for AST snippet resolution")

    lines = _read_lines(file_path)
    n = len(lines)

    try:
        outline_nodes = nexus_map_codebase.parse_file_outline(file_path)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse Python AST for {file_path}: {e}") from e

    # @beacon[
    #   id=auto-beacon@get_snippet_for_ast_qualname._iter_nodes-px6e,
    #   role=get_snippet_for_ast_qualname._iter_nodes,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _iter_nodes(nodes: Iterable[dict]) -> Iterable[dict]:
        for node in nodes or []:
            if isinstance(node, dict):
                yield node
                for ch in node.get("children") or []:
                    if isinstance(ch, dict):
                        yield from _iter_nodes([ch])

    matches: List[dict] = []
    for node in _iter_nodes(outline_nodes):
        qual = node.get("ast_qualname")
        if isinstance(qual, str) and qual == ast_qualname:
            matches.append(node)

    if not matches:
        raise RuntimeError(
            f"AST_QUALNAME {ast_qualname!r} not found in Python file {file_path!r}"
        )
    if len(matches) > 1:
        raise RuntimeError(
            f"AST_QUALNAME {ast_qualname!r} is ambiguous in Python file {file_path!r} "
            f"({len(matches)} matches); refresh Cartographer mapping."
        )

    node = matches[0]
    start = node.get("orig_lineno_start_unused")
    end = node.get("orig_lineno_end_unused") or start
    if not isinstance(start, int) or start <= 0:
        raise RuntimeError(
            f"AST node {ast_qualname!r} has invalid start line {start!r} in {file_path!r}"
        )
    if not isinstance(end, int) or end < start:
        end = start

    core_start = start
    core_end = end
    start_line = max(1, core_start - context)
    end_line = min(n, core_end + context)

    metadata = {
        "resolution_strategy": "ast_qualname_exact",
        "confidence": 1.0,
        "ambiguity": "none",
        "candidates": None,
    }
    return start_line, end_line, lines, core_start, core_end, core_start, metadata


# @beacon[
#   id=carto-js-ts@get_snippet_for_ast_qualname_js_ts,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,ra-snippet-range-ast-js-ts,f9-f12-handlers,ra-read-text-snippet,carto-fwd-source,
#   kind=span,
# ]
# JS/TS AST-qualname snippet helper.
# Locates JS/TS AST nodes by ast_qualname and returns a snippet
# using the same contract as the Python version.
# @beacon[
#   id=auto-beacon@get_snippet_for_ast_qualname_js_ts-txeb,
#   role=get_snippet_for_ast_qualname_js_ts,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def get_snippet_for_ast_qualname_js_ts(
    file_path: str,
    ast_qualname: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    ast_qualname = (ast_qualname or "").strip()
    if not ast_qualname:
        raise RuntimeError("Empty ast_qualname for AST snippet resolution (JS/TS)")

    lines = _read_lines(file_path)
    n = len(lines)

    try:
        outline_nodes = nexus_map_codebase.parse_js_ts_outline(file_path)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse JS/TS AST for {file_path}: {e}") from e

    # @beacon[
    #   id=auto-beacon@get_snippet_for_ast_qualname_js_ts._iter_nodes-w7ox,
    #   role=get_snippet_for_ast_qualname_js_ts._iter_nodes,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _iter_nodes(nodes: Iterable[dict]) -> Iterable[dict]:
        for node in nodes or []:
            if isinstance(node, dict):
                yield node
                for ch in node.get("children") or []:
                    if isinstance(ch, dict):
                        yield from _iter_nodes([ch])

    matches: List[dict] = []
    for node in _iter_nodes(outline_nodes):
        qual = node.get("ast_qualname")
        if isinstance(qual, str) and qual == ast_qualname:
            matches.append(node)

    if not matches:
        raise RuntimeError(
            f"AST_QUALNAME {ast_qualname!r} not found in JS/TS file {file_path!r}"
        )
    if len(matches) > 1:
        raise RuntimeError(
            f"AST_QUALNAME {ast_qualname!r} is ambiguous in JS/TS file {file_path!r} "
            f"({len(matches)} matches); refresh Cartographer mapping."
        )

    node = matches[0]
    start = node.get("orig_lineno_start_unused")
    end = node.get("orig_lineno_end_unused") or start
    if not isinstance(start, int) or start <= 0:
        raise RuntimeError(
            f"AST node {ast_qualname!r} has invalid start line {start!r} in {file_path!r}"
        )
    if not isinstance(end, int) or end < start:
        end = start

    core_start = start
    core_end = end
    start_line = max(1, core_start - context)
    end_line = min(n, core_end + context)

    metadata = {
        "resolution_strategy": "js_ts_ast_qualname_exact",
        "confidence": 1.0,
        "ambiguity": "none",
        "candidates": None,
    }
    return start_line, end_line, lines, core_start, core_end, core_start, metadata


# @beacon[
#   id=auto-beacon@get_snippet_for_ast_qualname_vue-3v1c,
#   role=ƒ get_snippet_for_ast_qualname_vue(file_path: str, ast_qualname: str, context: int),
#   slice_labels=carto-js-ts,ra-read-text-snippet,carto-fwd-source,
#   kind=ast,
# ]
def get_snippet_for_ast_qualname_vue(
    file_path: str,
    ast_qualname: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    """Resolve snippet for a Vue script AST node identified by its AST_QUALNAME.

    Strategy:
    - Use nexus_map_codebase.parse_vue_outline(...) to obtain the rebased
      JS/TS AST nodes (which already have absolute file line numbers).
    - Match ast_qualname exactly.
    """
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    ast_qualname = (ast_qualname or "").strip()
    if not ast_qualname:
        raise RuntimeError("Empty ast_qualname for Vue AST snippet resolution")

    lines = _read_lines(file_path)
    n = len(lines)

    try:
        outline_nodes = nexus_map_codebase.parse_vue_outline(file_path)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Failed to parse Vue outline for {file_path}: {e}") from e

    # @beacon[
    #   id=auto-beacon@get_snippet_for_ast_qualname_vue._iter_nodes-nrz9,
    #   role=get_snippet_for_ast_qualname_vue._iter_nodes,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _iter_nodes(nodes: Iterable[dict]) -> Iterable[dict]:
        for node in nodes or []:
            if isinstance(node, dict):
                yield node
                for ch in node.get("children") or []:
                    if isinstance(ch, dict):
                        yield from _iter_nodes([ch])

    matches: List[dict] = []
    for node in _iter_nodes(outline_nodes):
        qual = node.get("ast_qualname")
        if isinstance(qual, str) and qual == ast_qualname:
            matches.append(node)

    if not matches:
        raise RuntimeError(
            f"AST_QUALNAME {ast_qualname!r} not found in Vue file {file_path!r}"
        )
    if len(matches) > 1:
        raise RuntimeError(
            f"AST_QUALNAME {ast_qualname!r} is ambiguous in Vue file {file_path!r} "
            f"({len(matches)} matches); refresh Cartographer mapping."
        )

    node = matches[0]
    start = node.get("orig_lineno_start_unused")
    end = node.get("orig_lineno_end_unused") or start
    if not isinstance(start, int) or start <= 0:
        raise RuntimeError(
            f"AST node {ast_qualname!r} has invalid start line {start!r} in {file_path!r}"
        )
    if not isinstance(end, int) or end < start:
        end = start

    core_start = start
    core_end = end
    start_line = max(1, core_start - context)
    end_line = min(n, core_end + context)

    metadata = {
        "resolution_strategy": "vue_ast_qualname_exact",
        "confidence": 1.0,
        "ambiguity": "none",
        "candidates": None,
    }
    return start_line, end_line, lines, core_start, core_end, core_start, metadata


# @beacon[
#   id=auto-beacon@_vue_snippet_for_beacon-b4vr,
#   role=_vue_snippet_for_beacon,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def _vue_snippet_for_beacon(
    file_path: str,
    beacon_id: str,
    context: int,
) -> Tuple[int, int, List[str], int, int, int]:
    """Beacon snippet helper for .vue files.

    Supports:
    - AST beacons in <script> blocks (via parse_vue_outline + note metadata)
    - SPAN beacons in <template>, <script>, and <style> (via delimiter scanning)
    """
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase could not be imported")

    lines = _read_lines(file_path)
    n = len(lines)
    target = (beacon_id or "").strip()
    if not target:
        raise RuntimeError("Empty beacon id for Vue beacon snippet resolution")

    # 1) Try AST-path using the mapped outline (script beacons decorate AST nodes).
    try:
        outline_nodes = nexus_map_codebase.parse_vue_outline(file_path)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        outline_nodes = []

    # @beacon[
    #   id=auto-beacon@_vue_snippet_for_beacon._iter_nodes-drx2,
    #   role=_vue_snippet_for_beacon._iter_nodes,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _iter_nodes(nodes: Iterable[dict]) -> Iterable[dict]:
        for node in nodes or []:
            if isinstance(node, dict):
                yield node
                for ch in node.get("children") or []:
                    if isinstance(ch, dict):
                        yield from _iter_nodes([ch])

    ast_hit: Optional[dict] = None
    for node in _iter_nodes(outline_nodes):
        note = node.get("note") or ""
        if not isinstance(note, str) or "BEACON (JS/TS AST)" not in note:
            continue
        for ln in note.splitlines():
            s = ln.strip()
            if s.startswith("id:") and s.split(":", 1)[1].strip() == target:
                ast_hit = node
                break
        if ast_hit is not None:
            break

    # @beacon[
    #   id=auto-beacon@_vue_snippet_for_beacon._find_beacon_comment_line-lnh9,
    #   role=_vue_snippet_for_beacon._find_beacon_comment_line,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _find_beacon_comment_line() -> Optional[int]:
        # Best-effort: find the line that contains '@beacon[' and 'id=<target>' within the same block.
        i = 1
        while i <= n:
            if "@beacon[" not in lines[i - 1]:
                i += 1
                continue
            j = i
            block = [lines[i - 1]]
            while j + 1 <= n and "]" not in lines[j - 1]:
                j += 1
                block.append(lines[j - 1])
                if "]" in lines[j - 1]:
                    break
            block_text = "\n".join(block)
            if f"id={target}" in block_text:
                return i
            i = j + 1
        return None

    # @beacon[
    #   id=auto-beacon@_vue_snippet_for_beacon._comment_block_span-lcml,
    #   role=_vue_snippet_for_beacon._comment_block_span,
    #   slice_labels=carto-fwd-source,
    #   kind=ast,
    # ]
    def _comment_block_span(comment_line: int) -> Tuple[int, int]:
        # Expand to include a leading '<!--' line when present.
        start = comment_line
        if comment_line > 1 and lines[comment_line - 2].strip() == "<!--":
            start = comment_line - 1
        end = comment_line
        j = comment_line
        while j <= n:
            if "]" in lines[j - 1]:
                end = j
                break
            j += 1
        # Include trailing '-->' when present.
        if end < n and lines[end].strip() == "-->":
            end = end + 1
        return start, end

    # AST hit: use node range as core, prepend beacon comment if found.
    if ast_hit is not None:
        start_code = ast_hit.get("orig_lineno_start_unused")
        end_code = ast_hit.get("orig_lineno_end_unused")
        if isinstance(start_code, int) and isinstance(end_code, int) and start_code > 0 and end_code >= start_code:
            cl = _find_beacon_comment_line()
            core_start = start_code
            if cl is not None:
                cb_start, _cb_end = _comment_block_span(cl)
                core_start = min(core_start, cb_start)
            core_end = end_code
            start_line = max(1, core_start - context)
            end_line = min(n, core_end + context)
            beacon_line = cl if cl is not None else start_code
            return start_line, end_line, lines, core_start, core_end, beacon_line

    # 2) Span path: find opening beacon block and optional close block.
    open_line = _find_beacon_comment_line()
    if open_line is None:
        raise RuntimeError(f"Beacon id {beacon_id!r} not found in Vue file {file_path!r}")

    cb_start, cb_end = _comment_block_span(open_line)

    # Find close block with matching id
    close_line: Optional[int] = None
    j = cb_end + 1
    while j <= n:
        if "@beacon-close[" not in lines[j - 1]:
            j += 1
            continue
        k = j
        block = [lines[j - 1]]
        while k + 1 <= n and "]" not in lines[k - 1]:
            k += 1
            block.append(lines[k - 1])
            if "]" in lines[k - 1]:
                break
        block_text = "\n".join(block)
        if f"id={target}" in block_text:
            close_line = j
            break
        j = k + 1

    if close_line is not None:
        core_start = cb_start
        core_end = max(cb_end, close_line - 1)
        # Span body ends right before close block begins.
        body_end = close_line - 1
        core_end = max(core_end, body_end)
    else:
        # Single-beacon heuristic: include the first following non-blank line.
        anchor = cb_end
        j = cb_end + 1
        while j <= n:
            s = lines[j - 1].strip()
            if not s:
                j += 1
                continue
            # Skip comment-like lines for all syntaxes.
            if s.startswith("//") or s.startswith("/*") or s.startswith("*") or s.startswith("--"):
                j += 1
                continue
            anchor = j
            break
        core_start = cb_start
        core_end = anchor

    start_line = max(1, core_start - context)
    end_line = min(n, core_end + context)
    beacon_line = open_line
    return start_line, end_line, lines, core_start, core_end, beacon_line


# @beacon-close[
#   id=bocsv1@multilang-resolution-core,
# ]
# CORE V1 KEEPER:
# Keep the public snippet surface centered on get_snippet_data, AST_QUALNAME
# resolution, and MD_PATH heading resolution. These are the installable API
# contract that other tools and agents build on.
# @beacon[
#   id=bocsv1@public-snippet-api-core,
#   role=🔱 core keeper: public snippet api plus ast-qualname and md-path resolution,
#   slice_labels=nexus-portability,nexus-core-v1,carto-fwd-source,
#   kind=span,
#   show_span=false,
# ]
# ---------------------------------------------------------------------------
# Public library API: beacon snippet extraction
# ---------------------------------------------------------------------------


# @beacon[
#   id=carto-js-ts@get_snippet_data,
#   role=🔱 carto-js-ts,
#   slice_labels=carto-js-ts,carto-js-ts-snippets,nexus-md-header-path,ra-snippet-range,f9-f12-handlers,ra-read-text-snippet,carto-fwd-source,
#   kind=span,
# ]
# Phase 3 JS/TS: central dispatch point for snippet resolution.
# This will be extended so that .js/.ts/.tsx files route to JS/TS-
# specific helpers alongside the existing Python/Markdown/SQL/SH
# paths.
# Likely new helpers (names tentative):
#   - _js_ts_snippet_for_beacon(file_path, beacon_id, context)
#   - _js_ts_resolve_ast_node_heuristic(file_path, node_name, parent_names, context)
#   - get_snippet_for_ast_qualname_js_ts(file_path, ast_qualname, context)
# @beacon[
#   id=auto-beacon@get_snippet_data-bk2v,
#   role=get_snippet_data,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def get_snippet_data(
    file_path: str,
    beacon_id: str,
    context: int,
    node_name: str | None = None,
    parent_names: List[str] | None = None,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    """Return (start_line, end_line, lines, core_start, core_end, beacon_line, metadata).

    - `start_line` / `end_line` include the requested `context` lines around
      the core region.
    - `core_start` / `core_end` mark the minimal span that always contains the
      associated beacon comment block (if any) and the relevant code span.
    - `beacon_line` is the exact line of the @beacon[...] tag itself (for
      editor navigation independent of context/core) *or* the primary anchor
      line for non-beacon AST nodes.
    - `metadata` describes how the snippet was resolved (AST vs token search).

    Callers that only care about the visible window can ignore `core_*`,
    `beacon_line`, and `metadata`. Callers that want to drive an editor to the
    beacon tag line (e.g., Windsurf `-g file:line`) should use `beacon_line`.
    """
    file_path = os.path.abspath(file_path)
    ext = Path(file_path).suffix.lower()

    if not os.path.isfile(file_path):
        raise RuntimeError(f"Source file not found: {file_path}")

    # Non-beacon AST node path: node_name provided → use AST-first
    # resolver. For beacon-based lookups we call this function without
    # node_name, which triggers the original beacon-centric behavior.
    if ext == ".py" and node_name is not None:
        return _python_resolve_ast_node_heuristic(
            file_path,
            node_name,
            parent_names or [],
            context,
        )
    if ext in {".js", ".jsx", ".ts", ".tsx"} and node_name is not None:
        return _js_ts_resolve_ast_node_heuristic(
            file_path,
            node_name,
            parent_names or [],
            context,
        )

    if ext == ".py":
        start, end, lines, core_start, core_end, beacon_line = _python_snippet_for_beacon(
            file_path, beacon_id, context
        )
    elif ext in {".js", ".jsx", ".ts", ".tsx"}:
        start, end, lines, core_start, core_end, beacon_line = _js_ts_snippet_for_beacon(
            file_path, beacon_id, context
        )
    elif ext == ".vue":
        start, end, lines, core_start, core_end, beacon_line = _vue_snippet_for_beacon(
            file_path, beacon_id, context
        )
    elif ext in {".md", ".markdown"}:
        start, end, lines, core_start, core_end, beacon_line = _markdown_snippet_for_beacon(
            file_path, beacon_id, context
        )
    elif ext == ".sql":
        start, end, lines, core_start, core_end, beacon_line = _sql_snippet_for_beacon(
            file_path, beacon_id, context
        )
    elif ext in {".yml", ".yaml"}:
        start, end, lines, core_start, core_end, beacon_line = _yaml_snippet_for_beacon(
            file_path, beacon_id, context
        )
    elif ext == ".sh":
        start, end, lines, core_start, core_end, beacon_line = _sh_snippet_for_beacon(
            file_path, beacon_id, context
        )
    else:
        raise RuntimeError(f"Unsupported file extension for beacon snippets: {ext}")

    # Legacy beacon path: wrap in metadata for callers that expect the
    # enriched return shape.
    metadata = {
        "resolution_strategy": "beacon",
        "confidence": 1.0,
        "ambiguity": "none",
        "candidates": None,
    }
    return start, end, lines, core_start, core_end, beacon_line, metadata


# SPLIT BOUNDARY:
# The thin human CLI is convenient, but it can move to a wrapper script if
# Core v1 wants the library API packaged separately from a standalone command.
# @beacon[
#   id=bocsv1@cli-wrapper-boundary,
#   role=boundary split: thin standalone cli wrapper around core snippet library,
#   slice_labels=nexus-portability,nexus-split-boundary,
#   kind=span,
#   show_span=false,
# ]
# @beacon[
#   id=auto-beacon@extract_snippet-tecr,
#   role=extract_snippet,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def extract_snippet(file_path: str, beacon_id: str, context: int) -> None:
    """CLI wrapper: resolve snippet and print with line numbers for humans."""
    start, end, lines, _core_start, _core_end, _beacon_line, _meta = get_snippet_data(
        file_path, beacon_id, context
    )
    _print_snippet(os.path.abspath(file_path), beacon_id, start, end, lines)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@main-qhb6,
#   role=main,
#   slice_labels=carto-fwd-source,
#   kind=ast,
# ]
def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Beacon-aware helpers for source files: extract snippets around "
            "a given beacon id (Python/Markdown/SQL)."
        )
    )

    parser.add_argument(
        "file",
        help="Path to the source file (Python/Markdown/SQL)",
    )
    parser.add_argument(
        "beacon_id",
        help="Beacon id to locate (e.g. model:forward@1)",
    )
    parser.add_argument(
        "--context",
        type=int,
        default=10,
        help="Number of context lines before/after the beacon (default: 10)",
    )

    args = parser.parse_args(argv)

    try:
        extract_snippet(args.file, args.beacon_id, args.context)
    except Exception as e:  # noqa: BLE001
        print(f"[beacon_obtain_code_snippet] ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()


# @beacon-close[
#   id=bocsv1@cli-wrapper-boundary,
# ]
# @beacon[
#   id=auto-beacon@get_snippet_for_md_path-8iyg,
#   role=ƒ _md_beacon_has_brief_label(file_path: str, heading_line: int),
#   slice_labels=nexus-md-header-path,ra-snippet-range-ast-md,f9-f12-handlers,ra-read-text-snippet,carto-fwd-markdown,
#   kind=ast,
# ]
def _md_beacon_has_brief_label(file_path: str, heading_line: int) -> bool:
    """Check whether the on-disk MD beacon decorating a heading has a brief label.

    "Brief" labels are slice_labels that are exactly ``b`` or start with ``b-``.
    When present on the beacon directly above a heading, the snippet retrieval
    for that heading should stop at the next heading of ANY level (rather than
    the default "next heading of same-or-higher level" which includes nested
    subsections).

    This is a Markdown-only feature controlled by the user adding ``#b`` or
    ``#b-*`` as a Workflowy tag on the heading node; F12 then promotes those
    tags to slice_labels on the on-disk beacon block, where this function
    discovers them.

    Returns False on any error (e.g., no beacon directly above the heading,
    parse failure). Brief mode is purely opt-in.
    """
    if heading_line <= 1:
        return False

    if nexus_map_codebase is None:
        return False

    try:
        lines = _read_lines(file_path)
    except Exception:  # noqa: BLE001
        return False

    if heading_line > len(lines):
        return False

    try:
        beacons = nexus_map_codebase.parse_markdown_beacon_blocks(lines)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return False

    if not beacons:
        return False

    # Find the closest beacon block whose closing '-->' sits in the few lines
    # immediately above the heading line. apply_markdown_beacons inserts AST
    # beacon blocks directly above the heading, so the gap is typically zero
    # or one blank line. We search up to ~6 lines above to be lenient toward
    # mdformat reformatting.
    # @beacon[
    #   id=auto-beacon@_md_beacon_has_brief_label.LOOKBACK-wrzm,
    #   role=_md_beacon_has_brief_label.LOOKBACK,
    #   slice_labels=carto-fwd-markdown,
    #   kind=ast,
    # ]
    LOOKBACK = 6
    chosen: Optional[dict[str, Any]] = None
    for b in beacons:
        cl = b.get("comment_line")
        if not isinstance(cl, int) or cl <= 0 or cl >= heading_line:
            continue
        # Walk forward from comment_line to find the closing '-->'.
        block_end = cl
        j = cl
        while j <= len(lines):
            if "-->" in lines[j - 1]:
                block_end = j
                break
            j += 1
        # Only consider beacons whose block ends within LOOKBACK lines above
        # the heading. Lines between block_end and heading_line should be
        # blank.
        if block_end >= heading_line:
            continue
        if heading_line - block_end > LOOKBACK:
            continue
        gap_lines = lines[block_end:heading_line - 1]
        if any(line.strip() for line in gap_lines):
            continue
        # Closer match wins (smaller gap).
        if chosen is None or block_end > int(chosen.get("_block_end") or 0):
            chosen = dict(b)
            chosen["_block_end"] = block_end

    if chosen is None:
        return False

    raw_labels = str(chosen.get("slice_labels") or "")
    if not raw_labels.strip():
        return False

    # slice_labels in beacon blocks are comma-separated (and may carry minor
    # whitespace). Split, strip, and check the brief rule.
    for token in raw_labels.split(","):
        label = token.strip()
        if not label:
            continue
        if label == "b" or label.startswith("b-"):
            return True
    return False


# @beacon[
#   id=auto-beacon@AmbiguousMdPathError-amb1,
#   role=AmbiguousMdPathError,
#   slice_labels=carto-fwd-markdown,
#   kind=ast,
# ]
class AmbiguousMdPathError(RuntimeError):
    """Raised when an MD_PATH chain matches >1 heading and no ordinal was given.

    Carries a structured ``candidates`` list (one dict per matching heading,
    in document order) so a caller / UI can present a disambiguation picker
    instead of silently guessing. Each candidate dict has:
        {"occurrence": 1-based int, "line": int, "hint": str}
    The string form remains human-readable for logs.
    """

    def __init__(self, message: str, candidates: List[dict]):
        super().__init__(message)
        self.candidates = candidates


# @beacon[
#   id=auto-beacon@_build_ambiguous_md_path_error-amb2,
#   role=_build_ambiguous_md_path_error,
#   slice_labels=carto-fwd-markdown,
#   kind=ast,
# ]
def _build_ambiguous_md_path_error(
    md_path_lines: List[str],
    file_path: str,
    candidates: List[tuple],
    lines: List[str],
    extra: str | None = None,
) -> "AmbiguousMdPathError":
    """Construct an AmbiguousMdPathError with per-candidate line + hint.

    ``candidates`` is the list of ``(heading_index, heading_dict)`` tuples from
    the resolver (already in document order). For each, derive a one-line hint
    from the file body under that heading: prefer a ``FILEBASE:`` line, else the
    first non-blank, non-metadata, non-fence content line; fall back to empty.
    """
    cand_info: List[dict] = []
    n = len(lines)
    for ordinal, (hidx, h) in enumerate(candidates, start=1):
        start = int(h.get("start_line") or 0)
        hint = ""
        if start > 0:
            # Scan a bounded window of body lines below the heading for a hint.
            for ln in range(start, min(start + 40, n)):
                if ln == start - 1:
                    continue
                raw = lines[ln] if 0 <= ln < n else ""
                s = raw.strip()
                if not s:
                    continue
                if s.startswith("FILEBASE:"):
                    hint = s
                    break
                # Skip heading lines, HTML comments, fences, and beacon markers.
                if s.startswith("#") or s.startswith("<!--") or s.startswith("-->"):
                    continue
                if s.startswith("```") or s.startswith("~~~"):
                    continue
                if s == "---" or s.startswith("MD_PATH") or s.startswith("BEACON ("):
                    continue
                # First real content line: use as the hint (trimmed).
                hint = s[:120]
                break
        cand_info.append({"occurrence": ordinal, "line": start, "hint": hint})

    summary = ", ".join(
        f"#{c['occurrence']}@line {c['line']}" + (f" ({c['hint']})" if c['hint'] else "")
        for c in cand_info
    )
    msg = (
        f"MD_PATH {md_path_lines!r} is ambiguous in Markdown file {file_path!r} "
        f"({len(cand_info)} matches): {summary}."
    )
    if extra:
        msg += f" [{extra}]"
    return AmbiguousMdPathError(msg, cand_info)


# @beacon[
#   id=auto-beacon@get_snippet_for_md_path-p8m9,
#   role=get_snippet_for_md_path,
#   slice_labels=carto-fwd-markdown,
#   kind=ast,
# ]
def get_snippet_for_md_path(
    file_path: str,
    md_path_lines: List[str],
    context: int,
    occurrence: int | None = None,
) -> Tuple[int, int, List[str], int, int, int, dict]:
    """Resolve snippet for a Markdown heading node identified by its MD_PATH.

    IMPORTANT: this function intentionally uses Cartographer's
    ``parse_markdown_structure(...)`` output rather than maintaining a separate
    markdown-it heading stack. F9/F10 snippet navigation must agree with F12+1
    and F12+3 about what counts as the Markdown outline. In May 2026 a separate
    snippet-only markdown-it parser failed on README-SCRATCH because blockquoted
    headings (e.g. ``> # ...``) reset the local stack even though Cartographer's
    parser correctly treats them as body content. Result: MD_PATH lookup failed
    and F9 fell through to a bad name-search guess. Keeping MD_PATH resolution
    anchored to Cartographer's parsed tree prevents parser drift.

    DUPLICATE-SIBLING DISAMBIGUATION (Option C, Dan June 2026)
    ---------------------------------------------------------
    MD_PATH is a *semantic path of heading texts*, NOT a unique key: Markdown
    legally allows two sibling headings with the same text under the same
    parent (e.g. two ``## Dump Bay`` under one Curation Capsule), so the same
    MD_PATH chain can match N>1 headings in document order. When the caller
    knows WHICH duplicate it wants (because it started from a specific
    Workflowy UUID and computed that node's ordinal among same-name siblings,
    ordered by the cache ``priority`` field), it passes ``occurrence`` (1-based
    document-order index). We then select the ``occurrence``-th matching
    candidate instead of raising on ambiguity. This is the disk-side twin of
    the Workflowy-side sibling ordinal; Workflowy order == disk document order
    is maintained by F12 reconcile.

    When ``occurrence`` is None and the chain is ambiguous we still RAISE, but
    the error now carries the candidate list (line + one-line hint per match)
    so a caller/UI can present a picker. We never silently guess.
    """
    if nexus_map_codebase is None:
        raise RuntimeError("nexus_map_codebase is not available for Markdown MD_PATH resolution")

    import re

    # Read source lines with the same control-character and LF-oriented line
    # semantics as Cartographer when those helpers are available.
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw_text = f.read()
        sanitizer = getattr(nexus_map_codebase, "_strip_disallowed_markdown_control_chars", None)
        if callable(sanitizer):
            raw_text = sanitizer(raw_text)
        splitter = getattr(nexus_map_codebase, "_markdown_source_lines", None)
        if callable(splitter):
            lines = splitter(raw_text)
        else:
            lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    except Exception:
        lines = _read_lines(file_path)
    n = len(lines)

    desired: List[tuple[int, str]] = []
    for raw in md_path_lines:
        s = (raw or "").strip()
        if not s:
            continue
        m = re.match(r"^(#{1,64})\s*(.*)$", s)
        if not m:
            raise RuntimeError(f"Invalid MD_PATH component {raw!r} in note")
        level = len(m.group(1))
        text = (m.group(2) or "").strip()
        norm = nexus_map_codebase.whiten_text_for_header_compare(text).casefold()
        desired.append((level, norm))

    if not desired:
        raise RuntimeError("Empty MD_PATH for Markdown snippet resolution")

    target_depth = len(desired)
    target_level = desired[-1][0]

    # Parse with Cartographer's canonical Markdown parser (same as F12+1).
    outline_nodes = nexus_map_codebase.parse_markdown_structure(file_path)
    if not outline_nodes:
        raise RuntimeError(f"No headings found while resolving MD_PATH for {file_path!r}")

    headings: List[dict] = []

    # @beacon[
    #   id=auto-beacon@get_snippet_for_md_path._extract_md_path-caur,
    #   role=get_snippet_for_md_path._extract_md_path,
    #   slice_labels=carto-fwd-markdown,
    #   kind=ast,
    # ]
    def _extract_md_path(note: str) -> List[str]:
        out: List[str] = []
        in_block = False
        for line in (note or "").splitlines():
            stripped = line.strip()
            if not in_block:
                if stripped == "MD_PATH:":
                    in_block = True
                continue
            if stripped == "---":
                break
            if stripped:
                out.append(stripped)
        return out

    # @beacon[
    #   id=auto-beacon@get_snippet_for_md_path._walk-3ftp,
    #   role=get_snippet_for_md_path._walk,
    #   slice_labels=carto-fwd-markdown,
    #   kind=ast,
    # ]
    def _walk(nodes: List[dict]) -> None:
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            note = node.get("note") or ""
            node_md = _extract_md_path(note)
            heading_line = node.get("_md_heading_line")
            if node_md and isinstance(heading_line, int) and heading_line > 0:
                last = node_md[-1].strip()
                m = re.match(r"^(#{1,64})\s*(.*)$", last)
                if m:
                    level = len(m.group(1))
                    path_norm: List[tuple[int, str]] = []
                    for raw_path_line in node_md:
                        pm = re.match(r"^(#{1,64})\s*(.*)$", raw_path_line.strip())
                        if not pm:
                            continue
                        p_level = len(pm.group(1))
                        p_text = (pm.group(2) or "").strip()
                        p_norm = nexus_map_codebase.whiten_text_for_header_compare(p_text).casefold()
                        path_norm.append((p_level, p_norm))
                    headings.append({
                        "level": level,
                        "path": path_norm,
                        "start_line": int(heading_line),
                    })
            _walk(node.get("children") or [])

    _walk(outline_nodes)
    headings.sort(key=lambda h: int(h.get("start_line") or 0))

    candidates: List[tuple[int, dict]] = []
    for i, h in enumerate(headings):
        path_chain = h.get("path") or []
        if len(path_chain) != target_depth:
            continue
        if all(
            path_chain[j][0] == desired[j][0] and path_chain[j][1] == desired[j][1]
            for j in range(target_depth)
        ):
            candidates.append((i, h))

    if not candidates:
        raise RuntimeError(
            f"MD_PATH {md_path_lines!r} not found in Markdown file {file_path!r}"
        )
    if len(candidates) > 1:
        # Ambiguous: same MD_PATH chain matches multiple sibling headings in
        # document order. If the caller supplied a 1-based occurrence ordinal
        # (Option C duplicate-sibling disambiguation), pick that candidate.
        if isinstance(occurrence, int) and occurrence >= 1:
            if occurrence > len(candidates):
                raise _build_ambiguous_md_path_error(
                    md_path_lines, file_path, candidates, lines,
                    extra=(
                        f"requested occurrence {occurrence} exceeds "
                        f"{len(candidates)} matches (cache/disk out of sync; "
                        f"refresh nodes cache or F12+1 this file)"
                    ),
                )
            match_index, match = candidates[occurrence - 1]
        else:
            # No ordinal hint: do NOT guess. Raise a rich, picker-friendly error.
            raise _build_ambiguous_md_path_error(
                md_path_lines, file_path, candidates, lines
            )
    else:
        match_index, match = candidates[0]
    heading_line = int(match.get("start_line") or 1)
    heading_level = int(match.get("level") or target_level)

    brief_mode = _md_beacon_has_brief_label(file_path, heading_line)
    termination_max_level = 64 if brief_mode else heading_level

    core_start = heading_line
    core_end = n
    for j in range(match_index + 1, len(headings)):
        other = headings[j]
        other_level = int(other.get("level") or 0)
        other_start = int(other.get("start_line") or 0)
        if other_level <= termination_max_level and other_start > 0:
            core_end = other_start - 1
            break

    if core_end < core_start:
        core_end = core_start

    start_line = max(1, core_start - context)
    end_line = min(n, core_end + context)

    metadata = {
        "resolution_strategy": "md_path_carto_brief" if brief_mode else "md_path_carto",
        "confidence": 1.0,
        "ambiguity": "none",
        "candidates": None,
        "brief_mode": brief_mode,
    }
    return start_line, end_line, lines, core_start, core_end, core_start, metadata


# @beacon-close[
#   id=bocsv1@public-snippet-api-core,
# ]
# @beacon-close[
#   id=bocsv1@file-core,
# ]
