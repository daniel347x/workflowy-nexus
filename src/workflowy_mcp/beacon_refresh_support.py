"""Data-only joins for source preparation, retention and terminal presentation.

The caller owns selection, the live claim, cancellation and Workflowy execution.
These components do not run jobs or acquire claims. Protected gesture callers
consume them only after work package J; no import here changes those callers.
"""
from __future__ import annotations

from collections import Counter
import copy
import hashlib
import os

from beacon_source import read_source_snapshot
from beacon_findings import (
    analyze_beacon_snapshot, beacon_snapshot_analysis_inputs, make_beacon_finding,
)
from .client.api_client_nexus import (
    _BEACON_LANGUAGE_BY_EXT, _import_cartographer_module,
    _is_cartographer_parse_error_sentinel, _WARN_NAME_TIMESTAMP_SUFFIX_RE,
    parse_cartographer_note_for_preview,
)


def _walk(nodes):
    for node in nodes:
        yield node
        yield from _walk(node.get("children") or [])


def _parse_errors(tree):
    return [{"name": n.get("name"), "note": n.get("note"),
             "section": bool(_section_key(parent))}
            for parent, n in _parents(tree)
            if _outline_unavailable(n)]


def _outline_unavailable(node):
    name = str(node.get("name") or "").strip()
    if _is_cartographer_parse_error_sentinel(name):
        return True
    match = _WARN_NAME_TIMESTAMP_SUFFIX_RE.match(name)
    base = match.group("base") if match else name
    return base in {"⚠️ JS/TS parsing not available", "⚠️ Vue parsing not available"}


def _parents(node):
    for child in node.get("children") or []:
        yield node, child
        yield from _parents(child)


def _section_key(node):
    # These are the mapper's explicit section identities, not source inference.
    fields = dict(line.split(": ", 1) for line in str(node.get("note") or "").splitlines()
                  if line.startswith(("VUE_SECTION: ", "VUE_START_TAG: ")))
    return (fields.get("VUE_SECTION"), fields.get("VUE_START_TAG")) if fields.get("VUE_SECTION") else None


def _finding_totals(result, rows):
    result.update(findings=rows[:200], findings_total=len(rows),
                  findings_by_code=dict(sorted(Counter(f["code"] for f in rows).items())),
                  findings_truncated=max(0, len(rows) - 200))


# @beacon[
#   id=beacon-refresh@prepare_beacon_source,
#   slice_labels=carto-fwd-source,beacon-writeback,
#   kind=ast,
#   comment=Prepares one final snapshot through claimed C0 alias and group hygiene then the shared map and finding core; optional alias/group exceptions become repair and warning data while later passes continue. Retains physical duplicate evidence and fresh external bytes after a refused commit without rerunning hygiene.,
# ]
def prepare_beacon_source(file_path, *, dry_run=False, claim_id=None, repo_root=None,
                          cancel_check=None, log_callback=None):
    """Return one map and current findings, beside unrecomputable repair events.

    Only a caller-supplied live claim authorizes the existing optional writers.
    Each pass owns its snapshot/commit; this adapter observes once after them,
    never reopens for mapping/checking. A CAS refusal ends optional hygiene and
    that one final read observes the external save (BR-02), not the stale plan.
    Dry/unclaimed paths never call a writer. ``snapshot`` and ``analysis_inputs``
    are in-process handoff values; aggregation omits them from serializable data.
    Physical duplicate occurrences project the existing core's verdict, including
    copies absent from the outline; no mapped-note count or extra read decides it.
    Optional alias/group exceptions are diagnostic data, not failed preparation;
    later passes and the single final observation still run. C0 and cancellation
    retain their existing exception semantics.
    """
    source = _import_cartographer_module()
    path = os.path.realpath(os.fspath(file_path))
    language = _BEACON_LANGUAGE_BY_EXT.get(os.path.splitext(path)[1].lower())
    result = {"file": path, "status": "prepared", "changed": False, "findings": [],
              "warnings": [], "events": [], "repair_outcomes": [], "snapshot": None,
              "analysis_inputs": None, "diagnostics": [],
              "check_target": {"verb": "check", "params": {"file_path": path, "min_severity": "info"}}}
    if language is not None and not dry_run and claim_id:
        passes = []
        if language == "markdown":
            passes.append(("c0", lambda: source.repair_markdown_c0_controls_on_disk(
                path, claim_id=claim_id, cancel_check=cancel_check, log_callback=log_callback)))
        passes.extend([
            ("aliases", lambda: source.normalize_beacon_comment_field_aliases_in_file(path)),
            ("groups", lambda: source.normalize_duplicate_ast_beacons_in_file(path)),
        ])
        for name, run in passes:
            # Cancellation is infrastructure, never a content/analysis finding.
            if cancel_check is not None and cancel_check():
                raise RuntimeError("Beacon preparation cancelled before optional hygiene.")
            if name in {"aliases", "groups"}:
                try:
                    outcome = run()
                except Exception as error:
                    detail = f"{type(error).__name__}: {error}"
                    label = "comment-field alias" if name == "aliases" else "duplicate AST beacon"
                    message = (f"refresh_file_node_beacons: {label} normalization failed "
                               f"for {path}: {detail}")
                    outcome = {"success": False, "changed": False, "error": detail,
                               "error_kind": "optional_hygiene_failed"}
                    result["warnings"].append({"type": "optional_hygiene_failed", "pass": name,
                                               "file": path, "message": message, "error": detail})
                    if log_callback is not None:
                        log_callback(message)
            else:
                outcome = run()
            result["repair_outcomes"].append({"pass": name, **outcome})
            result["events"].extend(copy.deepcopy(outcome.get("events") or []))
            result["warnings"].extend(copy.deepcopy(outcome.get("findings") or []))
            result["changed"] |= bool(outcome.get("success") and outcome.get("changed"))
            if outcome.get("error_kind") == "source_changed_since_plan":
                break
    try:
        snapshot = read_source_snapshot(path)
    except (UnicodeDecodeError, OSError) as error:
        kind = "not_utf8" if isinstance(error, UnicodeDecodeError) else "io_error"
        identity = {"state": "unreadable", "exception_type": type(error).__name__}
        if isinstance(error, UnicodeDecodeError):
            identity.update(undecodable_bytes_sha256=hashlib.sha256(error.object).hexdigest(),
                            start=error.start, end=error.end, reason=error.reason)
        else:
            identity["errno"] = error.errno
        code = "file_missing" if isinstance(error, FileNotFoundError) else "file_unreadable"
        if code == "file_missing":
            identity["state"] = "missing"
        result.update(status="failed", error=str(error), error_kind=kind,
                      unreadable_identity=identity)
        result["findings"] = [make_beacon_finding(
            path, 0, code, None, f"Source preparation cannot read this file ({type(error).__name__}: {error}).",
            {"exception": f"{type(error).__name__}: {error}", "error_kind": kind},
            unreadable_identity=identity, producer="beacon.refresh")]
        # Do not invent a line count or a decoded snapshot (BR-09).
        result["map"] = source._source_file_error(
            path, error, repo_root=repo_root, diagnostics=result["diagnostics"])
        if language is None:
            # Generic binary leaves are not failed semantic outlines. Keep
            # the mapper's existing leaf behavior and an explicit analysis skip.
            result.update(status="skipped", skip_reason="unsupported_extension", findings=[])
            result["warnings"].append({"file": path, "reason": "unsupported_extension", "read_error": str(error)})
        return result
    result["snapshot"] = snapshot
    result["file_sha256"] = snapshot.sha256
    tree = source.map_source_snapshot(snapshot, repo_root=repo_root, diagnostics=result["diagnostics"])
    result["map"] = tree
    errors = _parse_errors(tree)
    if errors:
        result["status"] = "failed" if any(not e["section"] for e in errors) else "partial_section"
    if language is None:
        result.update(status="skipped", skip_reason="unsupported_extension")
        result["warnings"].append({"file": path, "reason": "unsupported_extension"})
        return result
    try:
        inputs = beacon_snapshot_analysis_inputs(
            snapshot, language, source, outline=tree.get("children") or [], mapped_roots=[tree],
            parse_note=parse_cartographer_note_for_preview, mapper_errors=errors)
        result["analysis_inputs"] = inputs
        if "section_error" in inputs:
            result["findings"] = [make_beacon_finding(
                path, 0, "mapper_parse_error", None, "The Vue section analysis failed; independent scopes remain usable.",
                {"exception": inputs["section_error"]}, snapshot=snapshot, producer="beacon.refresh")]
        else:
            result["duplicate_source_beacon_ids"] = {
                bid: [{"name": bid, "path": f"{path}:{record['line']}", "line": record["line"]}
                      for record in inputs["structures"]["records"]
                      if record["marker"] == "open" and str(record["fields"].get("id") or "").strip() == bid]
                for bid in inputs["duplicate_ids"]}
            result["findings"] = analyze_beacon_snapshot(snapshot, **inputs, producer="beacon.refresh")
    except Exception as error:
        result["analysis_error"] = {"exception": type(error).__name__, "message": str(error)}
        result["findings"] = [make_beacon_finding(
            path, 0, "check_failed", None, "The file analyzer failed; its independent map remains applicable.",
            {"exception": f"{type(error).__name__}: {error}"}, snapshot=snapshot, producer="beacon.refresh")]
    if errors:
        result["warnings"].extend(errors)
    return result


# @beacon[
#   id=beacon-refresh@beacon_legacy_outcome,
#   slice_labels=beacon-writeback,
#   kind=ast,
#   comment=Delegates legacy evidence projection and classifies only explicit satisfied or safe-absence noops for J; unknown identity and rejected edits stay failures while the branch bulk seam consumes additive data without changing its trigger.,
# ]
def beacon_legacy_outcome(writer_result):
    """Project R7's precise satisfied reasons through U06's evidence adapter.

    The legacy wire synonyms for safe absence project to U06's already_absent
    vocabulary. This does not infer satisfaction from an unknown noop, nor turn
    an error into success. J consumes this classification in protected gates;
    the allowed bulk seam uses only its additive data until that join.
    """
    from .beacon_batch import project_plan_result

    reason = writer_result.get("noop_reason") or writer_result.get("reason")
    if reason in {"labels_already_absent", "no_beacon_at_target"}:
        reason = "already_absent"
    result = project_plan_result(None, writer_result)
    result["noop_reason"] = reason
    satisfied = (result.get("operation") == "noop" and not result.get("error") and
                 reason in {"already_satisfied", "already_absent"})
    result.update(writer_success=writer_result.get("success"), satisfied=satisfied)
    if result.get("error") or result.get("operation") in {None, "noop"}:
        result["success"] = satisfied
    else:
        result.setdefault("success", True)
    return result


# @beacon[
#   id=beacon-refresh@beacon_refresh_projection,
#   slice_labels=carto-fwd-source,
#   kind=ast,
#   comment=Projects explicit map diagnostics into whole-file retention or section-local reconciliation data before sentinel flattening; valid empty files remain authoritative and existing reconcile ambiguities stay visible without executing Workflowy operations.,
# ]
def beacon_refresh_projection(prepared, *, existing_children=()):
    """Describe the reconcile boundary; never seed, create, delete or write.

    ``reconcile_children=None`` means NO replacement plan for this scope, not
    an empty tree. For Vue, unique mapper section type/start-tag identities
    permit healthy sections to proceed while the failed subtree is retained.
    An unidentifiable failure retains the file, rather than guessing a section.
    J must consume this policy before promoting diagnostics or seeding IDs.
    """
    tree = prepared["map"]
    children = tree.get("children") or []
    failures = [n for n in _walk(children) if _outline_unavailable(n)]
    failed_sections = [n for n in children if _section_key(n) and
                       any(f is sub for sub in _walk([n]) for f in failures)]
    # Every failure must be within a uniquely identifiable top-level section.
    localized = bool(failures) and all(
        sum(any(f is sub for sub in _walk([section])) for section in failed_sections) == 1
        for f in failures)
    existing = list(existing_children)
    retained, sections = [], []
    if localized:
        for section in failed_sections:
            key = _section_key(section)
            matches = [n for n in existing if _section_key(n) == key]
            if sum(_section_key(n) == key for n in children) != 1 or len(matches) > 1:
                localized = False
                break
            retained.extend(matches)
            sections.append({"identity": list(key), "preserve_existing": True,
                             "existing_uuid": matches[0].get("id") if matches else None,
                             "reconcile_children": None, "create_allowed": False, "delete_allowed": False})
    preserve = bool(failures or (prepared.get("status") == "failed" and prepared.get("error"))) and not localized
    if preserve:
        retained = existing
    state = "parse_failed" if preserve else "partial_section" if failures else "valid"
    report = copy.deepcopy(tree.get("_beacon_reconcile_report") or {})
    return {"state": state, "preserve_existing": preserve,
            "reconcile_children": None if preserve else [n for n in children if n not in failed_sections],
            "create_allowed": not preserve, "delete_allowed": not preserve,
            "sections": sections if localized else [],
            "retained_uuids": [n["id"] for n in _walk(retained) if n.get("id")],
            "retained_sections": copy.deepcopy(retained) if localized else [],
            "findings": copy.deepcopy(prepared.get("findings") or []),
            "warnings": copy.deepcopy(prepared.get("warnings") or []),
            "reconcile_report": report, "ambiguities": report.get("ambiguous", []),
            "ambiguous_count": report.get("ambiguous_count", len(report.get("ambiguous", [])))}


# @beacon[
#   id=beacon-refresh@aggregate_beacon_outcomes,
#   slice_labels=carto-fwd-source,
#   kind=ast,
#   comment=Shallow-copies each attempted file row and supplies missing defaults without changing caller rows; keeps complete evidence and historical events beside a 200-finding preview with exact totals; performs no IO or analysis.,
# ]
def aggregate_beacon_outcomes(outcomes, *, warnings=(), events=()):
    """Aggregate final per-file observations, not every candidate's analysis.

    Supply one final finding set per file version. Per-node historical outcomes
    belong inside that file's detail. Neither the preview nor a severity changes
    file success. Full current findings and all historic events remain in files.
    Rows are shallow copies: only their missing top-level defaults are written.
    """
    files = []
    findings, all_warnings, all_events = [], list(copy.deepcopy(warnings)), list(copy.deepcopy(events))
    for outcome in outcomes:
        row = {k: v for k, v in outcome.items() if k not in {"snapshot", "analysis_inputs"}}
        row.setdefault("status", "failed" if row.get("error") else "completed")
        row.setdefault("changed", False)
        row.setdefault("findings", [])
        row.setdefault("check_target", {"verb": "check", "params": {"file_path": row["file"], "min_severity": "info"}})
        files.append(row)
        findings.extend(row["findings"])
        all_warnings.extend(row.get("warnings") or [])
        all_events.extend(row.get("events") or [])
        all_events.extend(row.get("omissions") or [])
        all_events.extend(row.get("relocations") or [])
    changed = list(dict.fromkeys(r["file"] for r in files if r["changed"]))
    result = {"files": files, "warnings": all_warnings, "warnings_total": len(all_warnings),
              "warnings_by_type": dict(sorted(Counter(
                  str(w.get("type") or w.get("code") or w.get("reason") or "warning")
                  if isinstance(w, dict) else "message" for w in all_warnings).items())),
              "warnings_truncated": 0, "events": all_events, "files_changed": changed,
              "changed": bool(changed)}
    _finding_totals(result, findings)
    result["summary_line"] = f"{len(files)} files · {len(findings)} findings · {len(all_events)} events"
    return result


# @beacon[
#   id=beacon-refresh@beacon_job_outcome,
#   slice_labels=carto-fwd-source,
#   kind=ast,
#   comment=Presents complete file outcomes with exact success failure skip counts; an owned aggregate avoids a run-wide deep copy and copies only phase8-mutated containers and rows; cancellation and infrastructure stay failures while committed disk work survives refresh failure.,
# ]
def beacon_job_outcome(aggregate, *, infrastructure_error=None, cancelled=False, phase8=None,
                       owns_aggregate=False):
    """Format terminal data independently of work already completed.

    Failed/skipped files never erase successful neighbours. Error-severity
    findings alone are advisory. ``phase8`` is a separate follow-up outcome,
    not a rollback of ``files_changed`` or of a committed file's disk outcome.
    Its ``files`` carry complete final findings (even [] for a clean file), not
    a capped top-level preview. They replace that file's pre-refresh finding
    set; historic disk events and the original publication outcome remain.
    ``owns_aggregate`` consumes a just-built aggregate the caller discards;
    phase8 still copies the containers and rows it changes, never caller rows.
    """
    result = aggregate if owns_aggregate else copy.deepcopy(aggregate)
    files = result["files"]
    failed = sum(r["status"] in {"failed", "error", "unavailable", "parse_failed"} for r in files)
    skipped = sum(r["status"] == "skipped" for r in files)
    successful = len(files) - failed - skipped
    useful = successful > 0 or bool(result["files_changed"])
    phase8_failed = bool(phase8 is not None and (phase8.get("success") is False or phase8.get("error")))
    if phase8 is not None:
        if owns_aggregate:
            result["warnings"] = list(result["warnings"])
            files = result["files"] = list(files)
        result["phase8"] = copy.deepcopy(phase8)
        result["warnings"].extend(copy.deepcopy(phase8.get("warnings") or []))
        refreshed = {r["file"]: r for r in phase8.get("files") or []}
        for index, row in enumerate(files):
            current = refreshed.pop(row["file"], None)
            if current is not None:
                if owns_aggregate:
                    row = files[index] = dict(row)
                row["findings"] = copy.deepcopy(current.get("findings") or [])
                row["refresh_outcome"] = copy.deepcopy(current)
                result["warnings"].extend(copy.deepcopy(current.get("warnings") or []))
        # Newly discovered refresh files remain complete under phase8.files.
        for current in refreshed.values():
            result["warnings"].extend(copy.deepcopy(current.get("warnings") or []))
        full = [f for row in files for f in row["findings"]]
        full.extend(f for row in refreshed.values() for f in row.get("findings") or [])
        _finding_totals(result, full)
        if phase8_failed:
            result["warnings"].append({"type": "phase8_refresh_failed", "error": phase8.get("error"),
                                       "disk_committed": bool(result["files_changed"])})
    problematic = bool(failed or skipped or result["findings_total"] or result["warnings"] or result["events"])
    status = ("failed" if infrastructure_error is not None or cancelled or not useful else
              "completed_with_warnings" if problematic else "completed")
    result.update(status=status, successful=successful, failed=failed, skipped=skipped,
                  partial_success=bool(useful and (failed or skipped or phase8_failed or infrastructure_error is not None or cancelled)),
                  success=status != "failed", cancelled=bool(cancelled))
    if infrastructure_error is not None:
        result["infrastructure_error"] = copy.deepcopy(infrastructure_error)
    result["warnings_total"] = len(result["warnings"])
    result["warnings_by_type"] = dict(sorted(Counter(
        str(w.get("type") or w.get("code") or w.get("reason") or "warning")
        if isinstance(w, dict) else "message" for w in result["warnings"]).items()))
    result["summary_line"] = (f"{successful} successful · {failed} failed · {skipped} skipped · "
                              f"{result['findings_total']} findings · {len(result['events'])} events")
    return result
