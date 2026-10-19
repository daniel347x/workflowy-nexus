"""Read-only inventory/observation adapter for the portable beacon findings core.

Each file is observed once. Scanner records, mapper and attachment inputs come
from that immutable snapshot; classification, identity and action data live in
``beacon_findings``. No source writes, leases, refreshes or cache operations.
"""
from __future__ import annotations

import hashlib
import os
from typing import Any, Mapping, Sequence

from .client.api_client_nexus import (
    _BEACON_LANGUAGE_BY_EXT,
    _extract_path_header_from_note,
    _import_cartographer_module,
    _is_cartographer_parse_error_sentinel,
    _path_value_looks_like_any_file,
    parse_cartographer_note_for_preview,
    resolve_cartographer_path_from_node,
)
from .f8_slice_policy import collect_subtree_ids
from beacon_source import read_source_snapshot
from beacon_findings import (
    BEACON_CHECK_CODES, SEVERITY_ORDER, analyze_beacon_snapshot, make_beacon_finding,
)


def _row(file: str, line: int, code: str, beacon_id: Any, message: str, detail: dict | None = None,
         **witness) -> dict:
    """Compatibility builder delegates every wire field to the common core."""
    return make_beacon_finding(file, line, code, beacon_id, message, detail, **witness)


def _sort_key(row: Mapping[str, Any]) -> tuple:
    return (row["file"], row["line"], SEVERITY_ORDER.index(row["severity"]),
            row["code"], row["finding_id"])


def _walk(node: Mapping[str, Any]):
    yield node
    for child in node.get("children") or []:
        yield from _walk(child)


def _node_line(node: Mapping[str, Any]) -> int:
    for key in ("orig_lineno_start_unused", "_md_heading_line"):
        value = node.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return 0


def _records(node: Mapping[str, Any]) -> list[dict]:
    return [
        payload
        for kind, payload in parse_cartographer_note_for_preview(str(node.get("note") or ""))
        if kind == "beacon"
    ]


# @beacon[
#   id=beacon-check@_snapshot_analysis_inputs,
#   slice_labels=carto-fwd-source,beacon-writeback,
#   kind=ast,
#   comment=Projects the shared snapshot mapper scanner attachment witnesses pure hygiene verdicts and advisory id evidence into immutable core inputs; canonical path and one observation supply every member without a source reread or private grouping policy.,
# ]
def _snapshot_analysis_inputs(snapshot, language, source, repo_root=None):
    """Project shared authorities, without classification or a second disk read."""
    mapper_errors = []
    try:
        tree = source.map_source_snapshot(snapshot, repo_root=repo_root)
    except Exception as error:
        mapper_errors.append({"exception": f"{type(error).__name__}: {error}"})
        tree = {"children": []}
    outline = tree.get("children") or []
    if language == "vue":
        try:
            sections = [s for s, _r in source._vue_section_records(snapshot)]
        except Exception as error:
            return {"section_error": f"{type(error).__name__}: {error}"}
    else:
        sections = None
    _lines, beacons = source._parse_snapshot_beacons_for_language(snapshot, language)
    records = source._beacon_edit_records(snapshot, language)
    structures = {"language": language, "records": records, "beacons": beacons, "sections": sections}
    index = source.beacon_attachment_index(snapshot, outline, structures)
    for block in index["blocks"]:
        beacon = block.get("beacon")
        if beacon:
            bid = (beacon.get("id") or "").strip()
            role = (beacon.get("role") or "").strip() or (bid.split("@", 1)[0] if "@" in bid else "")
            block["mapper_labels"] = source._canonicalize_slice_labels(beacon.get("slice_labels") or "", role)
            block["mapper_comment"] = source.strip_leading_decoration_symbols(beacon.get("comment"))
    for anchor in index["anchors"]:
        anchor["descriptor"] = source._beacon_anchor_descriptor(anchor)
    members = {b["owner"]: source._hygiene_member(snapshot, b) for b in index["blocks"]}
    for record in records:
        owner = record["opener_range"][0]
        if owner not in members:
            members[owner] = source._hygiene_member(snapshot, {
                "record": record, "owner": owner, "effective_kind": "close",
                "anchor": None, "gap": {},
            })
    mapped_nodes = []
    for node in _walk(tree):
        name = str(node.get("name") or "")
        if _is_cartographer_parse_error_sentinel(name):
            mapper_errors.append({"name": name, "note": str(node.get("note") or ""),
                                  "section": "VUE" in name})
        recs = _records(node)
        if recs:
            note = str(node.get("note") or "")
            section = ("template_element" if "BEACON (VUE TEMPLATE" in note else
                       "style_element" if "BEACON (VUE STYLE" in note else "script_element") if language == "vue" else None
            mapped_nodes.append({"line": _node_line(node), "symbol": node.get("ast_qualname"),
                                 "records": recs, "section_type": section})
    resemblance = [e for block in index["blocks"] for e in source.beacon_id_resemblance(
        snapshot, block, block["anchor"], index["anchors"], index["blocks"])]
    duplicate_ids = source._duplicate_beacon_ids([
        {"id": r["fields"].get("id")} for r in records if r["marker"] == "open"])
    taken = {r["fields"].get("id") for r in records if r["fields"].get("id")}
    id_suggestions = {}
    for bid in duplicate_ids:
        suggestions = []
        for block in index["blocks"]:
            if (block["record"]["fields"].get("id") or "").strip() == bid:
                new_id = source.allocate_beacon_id(taken, base_id=bid)
                taken.add(new_id)
                suggestions.append({"opener_start_byte": block["owner"], "new_id": new_id})
        id_suggestions[bid] = suggestions
    return {"structures": structures, "outline": outline, "attachment_index": index, "members": members,
            "duplicate_ids": duplicate_ids, "id_suggestions": id_suggestions,
            "mapped_nodes": mapped_nodes, "mapper_errors": mapper_errors,
            "hygiene": source.plan_beacon_hygiene(snapshot, structures, index),
            "aliases": source.plan_beacon_comment_aliases(snapshot, language), "resemblance": resemblance}


# @beacon[
#   id=beacon-check@check_beacon_file,
#   slice_labels=carto-fwd-source,beacon-writeback,
#   kind=ast,
#   comment=Observes one file once in binary mode then supplies shared snapshot mapper structural attachment and planner evidence to the portable findings core; every row pins that observation and no read invokes repairs or source rereads.,
# ]
def check_beacon_file(
    abs_path: str,
    *,
    display_path: str | None = None,
    repo_root: str | None = None,
) -> list[dict]:
    """Return physical findings from one immutable source observation.

    Unsupported extensions return no rows. IO/decode errors have explicit
    unreadable identities. Other analyzer exceptions propagate to the report
    adapter (per-file containment is the next U05 concern), never an empty map.
    ``repo_root`` affects display at the inventory adapter, never identity.
    """
    file = display_path or abs_path
    language = _BEACON_LANGUAGE_BY_EXT.get(os.path.splitext(abs_path)[1].lower())
    if language is None:
        return []
    try:
        snapshot = read_source_snapshot(abs_path)
    except (OSError, UnicodeDecodeError) as error:
        exc = f"{type(error).__name__}: {error}"
        identity = {"exception_type": type(error).__name__}
        if isinstance(error, UnicodeDecodeError):
            identity.update(undecodable_bytes_sha256=hashlib.sha256(error.object).hexdigest(),
                            start=error.start, end=error.end, reason=error.reason)
        else:
            identity["errno"] = error.errno
        return [_row(file, 0, "file_unreadable", None,
                     f"The file cannot be read as UTF-8 ({exc}); restore/read UTF-8 source and retry.",
                     {"exception": exc}, canonical_file=os.path.realpath(abs_path), unreadable_identity=identity)]
    if "@beacon" not in snapshot.parse_text:
        return []
    source = _import_cartographer_module()
    inputs = _snapshot_analysis_inputs(snapshot, language, source, repo_root=repo_root)
    if "section_error" in inputs:
        return [_row(file, 0, "mapper_parse_error", None,
                     "The Vue section analysis failed; inspect the exception and retry without changing source.",
                     {"exception": inputs["section_error"]}, snapshot=snapshot)]
    return _finish(analyze_beacon_snapshot(snapshot, **inputs, display_path=file), file)


def _finish(rows: list[dict], file: str) -> list[dict]:
    for row in rows:
        row["file"] = file
    rows.sort(key=_sort_key)
    return rows


def _display_path(abs_path: str, root_abs: str | None) -> str:
    if root_abs:
        try:
            rel = os.path.relpath(abs_path, root_abs)
        except ValueError:
            rel = ""
        if rel and rel != "." and not rel.startswith("..") and not os.path.isabs(rel):
            return rel.replace(os.sep, "/")
    return abs_path


def _file_header(node: Mapping[str, Any] | None) -> tuple[str, str] | None:
    header = _extract_path_header_from_note(str((node or {}).get("note") or (node or {}).get("no") or ""))
    if header and header[0] == "Path" and _path_value_looks_like_any_file(header[1]):
        return header
    return None


def collect_mapped_beacon_files(nodes_by_id: Mapping[str, Mapping], node_id: str) -> dict:
    """The beacon-language FILE nodes a mapped FILE, FOLDER or ``Root:`` node
    covers in the given cache, resolved to disk.

    Returns ``{"root_abs", "files", "missing", "skipped"}``; each file entry
    is ``{"abs_path", "display_path", "node_id"}`` (missing entries add
    ``"reason"``), sorted by ``display_path``.
    """
    target = nodes_by_id.get(node_id)
    if _file_header(target):
        candidates = [node_id]
    else:
        candidates = [
            cid for cid in collect_subtree_ids(nodes_by_id, [node_id])
            if _file_header(nodes_by_id.get(cid))
        ]

    root_abs = None
    target_abs = None
    try:
        resolved = resolve_cartographer_path_from_node(node_id=node_id, nodes_by_id=nodes_by_id)
        root_abs, target_abs = resolved.get("root_abs"), resolved.get("abs_path")
    except Exception:  # noqa: BLE001 -- an unresolvable target has no root
        pass
    if root_abs is None:
        header = _extract_path_header_from_note(str((target or {}).get("note") or (target or {}).get("no") or ""))
        if header and header[0] == "Root":
            root_abs = target_abs

    files: list[dict] = []
    missing: list[dict] = []
    skipped = 0
    for cid in candidates:
        _kind, value = _file_header(nodes_by_id.get(cid))
        if os.path.splitext(value)[1].lower() not in _BEACON_LANGUAGE_BY_EXT:
            skipped += 1
            continue
        try:
            abs_path = resolve_cartographer_path_from_node(node_id=cid, nodes_by_id=nodes_by_id)["abs_path"]
        except Exception as e:  # noqa: BLE001 -- recorded as missing
            missing.append({"abs_path": None, "display_path": value, "node_id": cid,
                            "reason": f"{type(e).__name__}: {e}"})
            continue
        entry = {"abs_path": abs_path, "display_path": _display_path(abs_path, root_abs), "node_id": cid}
        if not os.path.isfile(abs_path):
            missing.append({**entry, "reason": "no file on disk at the mapped path"})
            continue
        files.append(entry)
    files.sort(key=lambda f: f["display_path"])
    missing.sort(key=lambda f: f["display_path"])
    return {"root_abs": root_abs, "files": files, "missing": missing, "skipped": skipped}


# @beacon[
#   id=beacon-check@run_beacon_check,
#   slice_labels=carto-fwd-source,beacon-writeback,
#   kind=ast,
#   comment=Assembles one-snapshot file findings with complete aggregate counts and the legacy severity-first cap; paging and per-file exception containment are the next U05 concern.,
# ]
def run_beacon_check(
    files: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | None = None,
    missing: Sequence[Mapping[str, Any]] = (),
    skipped: int = 0,
    min_severity: str = "warning",
    max_rows: int = 300,
) -> dict:
    """Aggregate complete findings; this compatibility surface retains the
    existing cap until the paging concern replaces it. Counts cover all rows."""
    if min_severity not in SEVERITY_ORDER:
        raise ValueError(f"min_severity must be one of {SEVERITY_ORDER}, not {min_severity!r}")
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        raise ValueError(f"max_rows must be an integer >= 1, not {max_rows!r}")
    all_rows: list[dict] = []
    for m in missing:
        where = m.get("abs_path") or m.get("display_path")
        all_rows.append(_row(str(m.get("display_path") or m.get("abs_path") or ""), 0, "file_missing", None,
                             f"The map lists this file but nothing usable is on disk at {where} ({m.get('reason')}); refresh the map or restore the file.",
                             {"node_id": m.get("node_id"), "reason": m.get("reason")}, canonical_file=where,
                             unreadable_identity={"state": "missing", "node_id": m.get("node_id")}))
    for f in files:
        all_rows.extend(check_beacon_file(f["abs_path"], display_path=f.get("display_path"), repo_root=repo_root))
    all_rows.sort(key=_sort_key)
    by_severity = {s: 0 for s in SEVERITY_ORDER}
    by_code: dict[str, int] = {}
    for row in all_rows:
        by_severity[row["severity"]] += 1
        by_code[row["code"]] = by_code.get(row["code"], 0) + 1
    counts = {
        "files_checked": len(files), "files_skipped": int(skipped), "files_missing": len(missing),
        "files_unreadable": by_code.get("file_unreadable", 0),
        "files_with_problems": len({r["file"] for r in all_rows if r["severity"] != "info"}),
        "by_severity": by_severity, "by_code": dict(sorted(by_code.items())),
    }
    shown = SEVERITY_ORDER[:SEVERITY_ORDER.index(min_severity) + 1]
    kept: list[dict] = []
    eligible = 0
    for severity in shown:
        same = [r for r in all_rows if r["severity"] == severity]
        eligible += len(same)
        kept.extend(same[:max(0, max_rows - len(kept))])
    kept.sort(key=_sort_key)
    return {"summary_line": beacon_check_summary_line(all_rows, len(files)), "counts": counts,
            "rows": kept, "rows_truncated": eligible - len(kept), "min_severity": min_severity}


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def beacon_check_summary_line(rows: list[dict], files_checked: int) -> str:
    """One line over ALL common findings, never just a selected/capped view."""
    sev = {s: sum(1 for r in rows if r["severity"] == s) for s in SEVERITY_ORDER}
    base = (f"{_count(files_checked, 'file')} · {_count(sev['error'], 'error')} · "
            f"{_count(sev['warning'], 'warning')} · {sev['info']} info")
    problems = [r for r in rows if r["severity"] in ("error", "warning")]
    if not problems:
        return base
    if len(problems) == 1:
        r = problems[0]
        message = r["message"] if len(r["message"]) <= 110 else r["message"][:107] + "..."
        return f"{base} ({r['file']}:{r['line']} {r['code']} — {message})"
    groups: list[str] = []
    for severity in ("error", "warning"):
        codes: dict[str, int] = {}
        for r in problems:
            if r["severity"] == severity:
                codes[r["code"]] = codes.get(r["code"], 0) + 1
        groups.extend(f"{c} ×{n}" for c, n in sorted(codes.items(), key=lambda kv: (-kv[1], kv[0])))
    shown = ", ".join(groups[:4]) + (", ..." if len(groups) > 4 else "")
    return f"{base} ({shown})"
