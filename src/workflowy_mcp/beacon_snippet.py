"""Read-only client/front projections for the single disk snippet authority.

No cache reload, source observation, grammar, writer or suppression lookup lives
here. The client supplies already-resolved identity; bocs owns source evidence.
"""
from __future__ import annotations

from functools import wraps
import json

from beacon_mutation_contract import parse_beacon_note_metadata


def snippet_note_identity(note):
    records = parse_beacon_note_metadata(note)
    ids = {record.get("id") for record in records if record.get("id")}
    kinds = {record.get("kind") for record in records if record.get("kind")}
    return (next(iter(ids)) if len(ids) == 1 else None,
            next(iter(kinds)) if len(kinds) == 1 else None, bool(records))


def mark_snippet_error(error, *, file_path=None, beacon_id=None, cause=None, resolved_node_id=None):
    """Preserve existing exception types/candidates and add typed extraction data."""
    data = {**getattr(cause, "source_extraction", {}), **getattr(error, "source_extraction", {})}
    if file_path is not None:
        data["file_path"] = file_path
    if beacon_id is not None:
        data["beacon_id"] = beacon_id
    if resolved_node_id is not None:
        data["resolved_node_id"] = resolved_node_id
    data.setdefault("exception_type", type(cause or error).__name__)
    data.setdefault("outcome", "ambiguous" if getattr(cause or error, "candidates", None) else "failed")
    if getattr(cause or error, "candidates", None) is not None:
        data["candidates"] = getattr(cause or error, "candidates")
        error.candidates = data["candidates"]
    error.source_extraction_failed = True
    error.source_extraction = data
    return error


# @beacon[
#   id=beacon-snippet@resolved_snippet_errors,
#   slice_labels=ra-read-text-snippet,nexus--mcp-api,
#   kind=ast,
#   comment=Exception-only adapter for the permitted resolved-node extraction seam; preserves its error types and candidates while marking resolved identity so later content or infrastructure failure cannot become a UUID miss or suppression-list lookup.,
# ]
def resolved_snippet_errors(function):
    """The resolved-node method is the boundary, not a handle resolver wrapper."""
    @wraps(function)
    async def extract(self, beacon_node_id, beacon_node, nodes_by_id, context=10):
        try:
            return await function(self, beacon_node_id, beacon_node, nodes_by_id, context)
        except Exception as error:
            bid, _kind, _present = snippet_note_identity(beacon_node.get("note") or beacon_node.get("no") or "")
            raise mark_snippet_error(error, beacon_id=getattr(error, "source_extraction", {}).get("beacon_id", bid),
                                     resolved_node_id=str(beacon_node.get("id") or beacon_node_id))
    return extract


def snippet_target(note, nodes_by_id, node, occurrence):
    """Delegate cached twin evidence to U03; a cache line alone is never used."""
    import nexus_map_codebase as source
    import beacon_obtain_code_snippet as snippets
    return snippets.snippet_target_from_note(note, occurrence=occurrence,
                                             twin_witness=source._beacon_cache_twin_witness(nodes_by_id, node))


def snippet_metadata_projection(metadata):
    return {key: metadata[key] for key in ("location", "findings", "finding", "observed", "analysis_error",
                                           "finding_scope", "outline_errors", "anchor_degradation") if key in metadata}


def snippet_error_code(error):
    return "source_extraction_failed" if getattr(error, "source_extraction_failed", False) else "source_read_failed"


def snippet_error_extra(error, existing=None):
    return {**(existing or {}), **getattr(error, "source_extraction", {})}


def append_snippet_findings(text, read):
    """Clean text stays byte-identical; degradation cannot masquerade as clean."""
    findings = read.get("findings") or []
    if not findings and not read.get("analysis_error") and read.get("resolution_strategy") != "degraded":
        return text
    codes = sorted({row["code"] for row in findings})
    notice = (f"⚠ Snippet {read.get('resolution_strategy') or 'read'}: {len(findings)} finding(s)"
              + (" (" + ", ".join(codes) + ")" if codes else "")
              + ("; analysis_error" if read.get("analysis_error") else "") + ". Source was not changed.")
    data = {key: read[key] for key in ("findings", "finding", "observed", "analysis_error", "finding_scope", "outline_errors", "anchor_degradation")
            if key in read}
    return text + "\n\n" + notice + "\nBEACON_FINDINGS_JSON\n```json\n" + json.dumps(data, ensure_ascii=False) + "\n```"


# @beacon[
#   id=beacon-snippet@format_beacon_snippet_result,
#   slice_labels=ra-read-text-snippet,nexus--mcp-api,
#   kind=ast,
#   comment=Projects the existing shared snippet renderer into text or JSON with strategy, own/paired-close location and same-snapshot findings; clean text is unchanged and degraded text carries a readable notice plus machine-readable complete snippet findings and a full-file check locator.,
# ]
def format_beacon_snippet_result(read, view, *, renderer, output_format="text"):
    """Presentation only; shared snippet_view owns all line/window/size guards."""
    text = renderer(read, view)
    if output_format == "json":
        location = read.get("location") or {key: read.get(key) for key in
                    ("file_path", "beacon_id", "beacon_line", "core_start_line", "core_end_line")}
        return {"text": text, "location": location, "resolution_strategy": read.get("resolution_strategy"),
                "findings": read.get("findings") or [], **{key: read[key] for key in
                ("finding", "observed", "analysis_error", "finding_scope", "outline_errors", "anchor_degradation") if key in read}}
    if output_format != "text":
        raise ValueError("format must be text or json")
    return append_snippet_findings(text, read)
