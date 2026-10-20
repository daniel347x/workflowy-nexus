"""Pure execution intents for explicitly selected current-disk findings.

The caller re-derives the finding from the supplied snapshot, and owns request
freshness, admission and publication. This module performs no IO. U01 records
own geometry, U03 renders field values, U04 owns alias normalization, and U02
proves every returned plan. No severity gate, automatic repair or preview token.

U06 R1 implements the field/delimiter/bounded-metadata/comment family. Structural
group, relocation and pair-choice dispatch is completed in the next R leg before
the public fix front is wired; an unfinished dispatch raises NotImplementedError
rather than pretending an offered resolution was unoffered or safely refused.
"""
from __future__ import annotations

import bisect
import copy
from collections import Counter
import hashlib
import json

import nexus_map_codebase as source
from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
from beacon_findings import beacon_member_key, canonical_beacon_file
from beacon_mutation_contract import (
    BeaconCommentIntent, parse_beacon_field_lines, resolve_beacon_comment,
    validate_beacon_comment_text,
)


FIELD_RESOLUTIONS = frozenset({
    "normalize", "insert_bracket", "insert_wrapper", "replace_metadata",
    "edit_metadata", "delete_metadata", "select_alternative", "set_field",
    "preserve_opaque", "rename_field", "delete_field", "convert_to_span",
    "edit_descriptive_field", "replace_comment", "append_comment", "keep", "retry",
})


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _schema_errors(value, schema, path="params"):
    """Consume the catalogue's JSON-schema vocabulary, including member ranges.

    This is parameter validation only, not a second action catalogue. In
    particular, allOf/if/then restricts a range to its selected physical member.
    JSON equality distinguishes booleans from integer member indices and accepts
    both the in-process tuple and serialized array spelling of recorded ranges.
    """
    errors = []
    if "enum" in schema and _json(value) not in [_json(v) for v in schema["enum"]]:
        errors.append(path + " is not an offered value")
    if "const" in schema and _json(value) != _json(schema["const"]):
        errors.append(path + " does not match const")
    kind = schema.get("type")
    valid = {"object": isinstance(value, dict), "array": isinstance(value, (list, tuple)),
             "integer": type(value) is int, "string": isinstance(value, str),
             "boolean": type(value) is bool, "null": value is None}
    if kind and not valid[kind]:
        return errors + [path + " must be " + kind]
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        errors.extend(path + "." + key + " is required" for key in schema.get("required", ()) if key not in value)
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                errors.extend(_schema_errors(item, properties[key], path + "." + key))
            elif extra is False:
                errors.append(path + "." + key + " is not allowed")
            elif isinstance(extra, dict):
                errors.extend(_schema_errors(item, extra, path + "." + key))
    if isinstance(value, (list, tuple)) and "items" in schema:
        for index, item in enumerate(value):
            errors.extend(_schema_errors(item, schema["items"], f"{path}[{index}]"))
    if type(value) is int and "minimum" in schema and value < schema["minimum"]:
        errors.append(path + " is below minimum")
    for subschema in schema.get("allOf", ()):
        errors.extend(_schema_errors(value, subschema, path))
    if "anyOf" in schema and all(_schema_errors(value, s, path) for s in schema["anyOf"]):
        errors.append(path + " matches no offered alternative")
    if "if" in schema and not _schema_errors(value, schema["if"], path):
        errors.extend(_schema_errors(value, schema.get("then", {}), path))
    return errors


def _refused(kind, message, **evidence):
    return {"success": False, "status": "stale" if kind == "finding_not_found" else "refused",
            "changed": False, "error_kind": kind, "error": message, "evidence": evidence,
            "edit_plan": None}


def _current_members(snapshot, finding, records):
    """Pin the already re-derived finding to this exact snapshot and U01 ranges."""
    observed = finding.get("observed") or {}
    if (observed.get("file_sha256") != snapshot.sha256 or
            observed.get("canonical_file") != canonical_beacon_file(snapshot.canonical_path)):
        raise ValueError("finding does not belong to the supplied snapshot")
    by_owner = {r["opener_range"][0]: r for r in records}
    bound = []
    members = finding.get("members") or []
    if _json(observed.get("member_fingerprints", [])) != _json([beacon_member_key(m) for m in members]):
        raise ValueError("finding member fingerprints do not match its observed witness")
    for member in members:
        record = by_owner.get(member.get("opener_start_byte"))
        if record is None:
            raise ValueError("finding member has no current physical record")
        owner, stop = record["opener_range"][0], record["read_end"]
        if (member.get("block_hash") != hashlib.sha256(snapshot.raw_bytes[owner:stop]).hexdigest() or
                _json(member.get("read_range")) != _json([owner, stop])):
            raise ValueError("finding member bytes changed")
        for key in ("opener_range", "field_ranges", "write_ranges", "section"):
            if _json(member.get(key)) != _json(record.get(key)):
                raise ValueError("finding member geometry changed: " + key)
        bound.append(record)
    return bound


def _state(record, fields=None, *, absent=False, complete=None):
    state = {"owner": record["opener_range"][0], "operation": "absent" if absent else "present",
             "marker": record["marker"], "fields": fields or {}}
    if complete is not None:
        state["complete"] = complete
    return state


def _delete_occurrences(record, occurrences):
    return [BeaconEdit(*loc["byte_range"], b"", record["opener_range"][0])
            for occurrence in occurrences for loc in occurrence["locations"]]


def _field_plan(snapshot, language, record, key, value):
    """Explicit values resolve only this field's repeats; U03 renders the value.

    Keep the first physical occurrence (and its exact prefix/delimiters), removing
    only subsequent located field text. Other ambiguous/opaque fields are not
    interpreted, normalized or used as a file-wide veto.
    """
    keys = {"comment", "comments"} if key == "comment" else {key}
    occurrences = [o for o in record["occurrences"] if o["key"] in keys]
    selected = copy.deepcopy(record)
    selected["occurrences"] = [o for o in record["occurrences"] if o["key"] not in keys] + occurrences[:1]
    # The caller supplied the interpretation of precisely this ambiguous field.
    ambiguous_raw = {o["raw"][0] for o in occurrences}
    selected["diagnostics"] = [d for d in record["diagnostics"] if not (
        d["code"] == "inline_field_ambiguity" and d["raw"] in ambiguous_raw)]
    errors = []
    edits = source._build_beacon_block_for_language(
        language, snapshot=snapshot, record=selected, field_updates={key: value}, field_errors=errors)
    if errors:
        raise ValueError("field has no safe rendering: " + str(errors))
    edits.extend(_delete_occurrences(record, occurrences[1:]))
    actual_key = occurrences[0]["key"] if occurrences else key
    expected = {actual_key: value if value is not None else ""}
    for removed in occurrences[1:]:
        if removed["key"] != actual_key:
            expected[removed["key"]] = None
    return edits, _state(record, expected)


def _line_at(snapshot, boundary):
    return min(bisect.bisect_right(snapshot.byte_offsets, boundary) - 1,
               len(snapshot.physical_lines) - 1)


def _prefixes(snapshot, record):
    """Serialize only inserted delimiter/field rows in the recorded comment form."""
    row = record["line"] - 1
    text = snapshot.physical_lines[row]
    indent = text[:len(text) - len(text.lstrip())]
    if record["comment_form"] == "line":
        prefix = snapshot.raw_bytes[snapshot.byte_offsets[row]:record["opener_range"][0]].decode("utf-8")
    else:
        prefix = indent + (" * " if record["comment_form"] == "block" else "")
    return prefix, prefix + "  "


def _newline(snapshot, boundary):
    row = _line_at(snapshot, boundary)
    return snapshot.line_endings[row] or next((e for e in snapshot.line_endings if e), "\n")


def _field_key_at(record, bounds):
    start, _stop = bounds
    occurrence = next((o for o in record["occurrences"] if o["byte_range"][0] == start), None)
    if occurrence:
        return occurrence["key"], occurrence
    row = next((i for i, r in enumerate(record["field_ranges"]) if tuple(r) == tuple(bounds)), None)
    if row is not None:
        # The shared parser, not another key/value regex, recognizes the opaque key.
        diagnostic = next((d for d in record["diagnostics"] if d["code"] == "unknown_field"
                           and d["raw"] == record["field_texts"][row]), None)
        if diagnostic:
            return diagnostic["key"], None
    raise ValueError("selected range does not start at a recorded field key")


def _id_updates(snapshot, language, record, value, records, taken):
    """Collision-check explicit ids; allocate only a missing requested id.

    Uniquely assigned closes come from U01's exact pairing, never resemblance.
    Ambiguous pairing needs the later structural-choice family, not open-only
    success disguised as a paired repair.
    """
    old = record["fields"].get("id")
    if not value and not old:
        value = source.allocate_beacon_id(taken, base_id="auto-beacon", random_parts=0)
    if value != old and value in taken:
        raise ValueError("requested id collides with a current or planned id: " + value)
    edits, intent = _field_plan(snapshot, language, record, "id", value)
    states, owners = [intent], [record["opener_range"][0]]
    if value != old and record["marker"] == "open":
        if record["pair_state"] == "ambiguous":
            raise ValueError("rename needs a selected pair or explicit open-only outcome")
        if record["closed"]:
            close = next(r for r in records if r["marker"] == "close" and
                         r["line"] == record["close_line"] and r["section"] == record["section"])
            close_edits, close_state = _field_plan(snapshot, language, close, "id", value)
            edits.extend(close_edits)
            states.append(close_state)
            owners.append(close["opener_range"][0])
    return edits, states, owners, value


def _identity_consequence(snapshot, old_ids, new_ids):
    return {"potential_workflowy_uuid_change": True, "stale_note_anchors": True,
            "old_ids": sorted(old_ids), "new_ids": sorted(new_ids),
            "in_scope_textual_dependants": [
                {"line": line, "text": text, "ids": sorted(bid for bid in old_ids if bid in text)}
                for line, text in enumerate(snapshot.physical_lines, 1)
                if any(bid in text for bid in old_ids)],
            "advisory": "Source metadata changed; cached note anchors and Workflowy identities may change on refresh."}


# @beacon[
#   id=beacon-resolutions@plan_beacon_resolution,
#   slice_labels=beacon-writeback,
#   kind=ast,
#   comment=Pure explicit catalogue field delimiter metadata and comment choices pin current members validate offered schemas collision-check current and planned ids and report identity consequences; delegates rendering alias policy and byte proof with no IO admission gate or preview requirement.,
# ]
def plan_beacon_resolution(snapshot, finding, resolution, params=None, *, language, planned_ids=None):
    """Return a verified U02 plan or a local refusal for one current finding.

    ``finding`` must already be re-derived from ``snapshot``. Request-level
    freshness/rebinding belongs to the fix front, not this pure component.
    ``planned_ids`` is the caller's accumulating request set, updated only after
    proof and id-collision checks succeed, including ids introduced by a bounded
    metadata replacement. Identity effects are advisory. Keep/retry/preserve_opaque
    have no plan and never publish.
    Structural dispatch not yet implemented in R1 raises NotImplementedError;
    no production front calls this partial component until R is complete.
    """
    option = next((o for o in finding.get("fix", {}).get("resolutions", ())
                   if o["resolution"] == resolution), None)
    if option is None:
        return _refused("resolution_not_offered", "resolution is not offered by this finding", resolution=resolution)
    params = {} if params is None else params
    try:
        errors = _schema_errors(params, option["params_schema"])
    except (TypeError, ValueError) as error:
        errors = [str(error)]
    if errors:
        return _refused("invalid_params", "parameters do not match this finding's schema", errors=errors)
    records = source._beacon_edit_records(snapshot, language)
    try:
        members = _current_members(snapshot, finding, records)
    except ValueError as error:
        return _refused("finding_not_found", str(error), observed=finding.get("observed"))
    if resolution in {"keep", "retry", "preserve_opaque"}:
        return {"success": True, "status": "noop", "changed": False, "edit_plan": None,
                "noop_reason": {"keep": "kept", "retry": "retry_read_only", "preserve_opaque": "opaque_preserved"}[resolution],
                "finding": finding, "consequences": []}
    if resolution not in FIELD_RESOLUTIONS:
        raise NotImplementedError("U06 R structural dispatch remains: " + resolution)
    record = members[params["member"]]
    owner = record["opener_range"][0]
    edits, states, owners, slots, consequences, reserved = [], [], [owner], [], [], set()
    taken = {r["fields"].get("id") for r in records if r["fields"].get("id")} | set(planned_ids or ())
    try:
        if resolution in {"set_field", "edit_descriptive_field", "convert_to_span", "replace_comment", "append_comment"}:
            key = "kind" if resolution == "convert_to_span" else "comment" if resolution.endswith("_comment") else params["field"]
            value = "span" if resolution == "convert_to_span" else params.get("value")
            if resolution in {"replace_comment", "append_comment"}:
                intent = (BeaconCommentIntent.replace(params["comment"]) if resolution == "replace_comment"
                          else BeaconCommentIntent.append(params["comment"]))
                resolved = resolve_beacon_comment(intent=intent, note_comment=None,
                    disk_comment=record["fields"].get("comment") or record["fields"].get("comments"),
                    beacon_exists_on_disk=True)
                value = resolved.resolved
                consequences.append({"comment": resolved.to_dict()})
            elif key in {"comment", "comments"}:
                value = validate_beacon_comment_text(value)
            if key == "id":
                edits, states, owners, value = _id_updates(snapshot, language, record, value, records, taken)
                reserved.add(value)
                old = record["fields"].get("id")
                if old and old != value:
                    consequences.append(_identity_consequence(snapshot, {old}, {value} if value else set()))
            else:
                edits, state = _field_plan(snapshot, language, record, key, value)
                states.append(state)
        elif resolution == "normalize":
            if finding["code"] == "legacy_field":
                alias = source.plan_beacon_comment_aliases(snapshot, language)["edit_plan"]
                edits = [e for e in alias.edits if e.owner == owner]
                states = [s for s in alias.intended_state if s["owner"] == owner]
                if not edits:
                    raise ValueError("shared alias planner offers no normalization for this member")
            elif finding["code"] == "duplicate_field" and finding["detail"].get("identical"):
                key = finding["detail"]["key"]
                occurrences = [o for o in record["occurrences"] if o["key"] == key]
                edits = _delete_occurrences(record, occurrences[1:])
                states = [_state(record, {key: occurrences[0]["value"]})]
            elif finding["code"] == "noncanonical_terminator":
                a = record["bracket_range"][1]
                row = _line_at(snapshot, a)
                b = snapshot.byte_offset(row + 1, len(snapshot.physical_lines[row]))
                edits = [BeaconEdit(a, b, b"", owner)]
                states = [_state(record, record["fields"], complete=True)]
            else:
                raise ValueError("shared evidence offers no canonical normalization for this member")
        elif resolution in {"insert_bracket", "insert_wrapper"}:
            boundary = params["boundary"]
            if boundary not in record["repair_candidates"].values():
                raise ValueError("boundary belongs to a different member")
            if resolution == "insert_bracket":
                prefix, _field_prefix = _prefixes(snapshot, record)
                text = _newline(snapshot, boundary) + prefix + "]"
                complete = not record["wrapper_open_range"] or bool(record["wrapper_range"])
            else:
                if not record["wrapper_open_range"]:
                    raise ValueError("selected member has no recorded wrapper opener")
                text = " -->" if record["comment_form"] == "html" else " */"
                complete = bool(record["bracket_range"])
            edits = [BeaconEdit(boundary, boundary, text.encode("utf-8"), owner)]
            slots = [boundary]
            states = [_state(record, record["fields"], complete=complete)]
        elif resolution in {"replace_metadata", "edit_metadata", "delete_metadata", "delete_field"}:
            a, b = params["range"]
            text = "" if resolution in {"delete_metadata", "delete_field"} else params["text"]
            edits = [BeaconEdit(a, b, text.encode("utf-8"), owner)]
            states = [_state(record, absent=(a <= owner < b))] if not text else [_state(record)]
        elif resolution == "rename_field":
            bounds, key = params["range"], params["field"]
            old_key, occurrence = _field_key_at(record, bounds)
            a = bounds[0]
            edits = [BeaconEdit(a, a + len(old_key.encode("utf-8")), key.encode("utf-8"), owner)]
            expected = {key: occurrence["value"]} if occurrence else {}
            states = [_state(record, expected)]
        elif resolution == "select_alternative":
            diagnostic = next(d for d in record["diagnostics"] if d["code"] == "inline_field_ambiguity"
                              and params["alternative"] in d["canonical_multiline"])
            occurrence = next(o for o in record["occurrences"] if o["raw"][0] == diagnostic["raw"])
            prefix, field_prefix = _prefixes(snapshot, record)
            ending = _newline(snapshot, occurrence["byte_range"][0])
            rows = params["alternative"]
            replacement = ending + ending.join(field_prefix + row for row in rows) + ending + prefix
            edits = [BeaconEdit(occurrence["byte_range"][0], occurrence["locations"][-1]["byte_range"][1],
                                replacement.encode("utf-8"), owner)]
            states = [_state(record, parse_beacon_field_lines(rows))]
        slots.extend(e.start_byte for e in edits if e.start_byte == e.end_byte)
        # Already-satisfied field values return no publishable plan (including
        # no byte-identical replace that would needlessly change mtime).
        edits = [e for e in edits if snapshot.raw_bytes[e.start_byte:e.end_byte] != e.replacement]
        plan = BeaconEditPlan(snapshot, language, tuple(edits), tuple(owners), tuple(states),
                              insertion_slots=tuple(sorted(set(slots))))
        proof = verify_beacon_edit_plan(plan, scanner=source._beacon_edit_records)
        if not proof["success"]:
            return {**proof, "status": "refused", "changed": False, "edit_plan": None}
        # Even a caller-selected raw metadata correction is not a back door
        # around the catalogue's current+planned id collision semantics. Count
        # openers only: an opener and its assigned close intentionally share id.
        candidate = source.source_snapshot_from_bytes(proof["candidate_bytes"], snapshot.canonical_path)
        after_records = source._beacon_edit_records(candidate, language)
        old_counts = Counter(r["fields"].get("id") for r in records if r["marker"] == "open" and r["fields"].get("id"))
        new_counts = Counter(r["fields"].get("id") for r in after_records if r["marker"] == "open" and r["fields"].get("id"))
        introduced = set(new_counts) - set(old_counts)
        collisions = {bid for bid, count in new_counts.items() if count > 1 and count > old_counts[bid]}
        collisions.update(introduced & taken)
        if collisions:
            raise ValueError("requested metadata ids collide with current or planned ids: " + str(sorted(collisions)))
        reserved.update(introduced)
        removed = set(old_counts) - set(new_counts)
        if (introduced or removed) and not consequences and record["fields"].get("id"):
            consequences.append(_identity_consequence(snapshot, removed, introduced))
    except (ValueError, StopIteration, KeyError) as error:
        return _refused("no_safe_geometry", str(error), member=params.get("member"), resolution=resolution)
    if planned_ids is not None:
        planned_ids.update(reserved)
    return {"success": True, "status": "planned" if edits else "noop", "changed": bool(edits),
            "noop_reason": None if edits else "already_satisfied", "edit_plan": plan if edits else None,
            "proof": proof, "finding": finding, "consequences": consequences,
            "affected_ids": sorted({v for v in [record["fields"].get("id"), *reserved] if v})}
