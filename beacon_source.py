"""Immutable source observations and physical coordinates for beacon consumers.

The original bytes are the authority. Decoding never translates newlines;
only a leading UTF-8 BOM is absent from the parse view. Physical lines are
CRLF, CR or LF, not the extra Unicode separators recognized by splitlines.
This module uses only the standard library and has no mutation machinery.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import re

from beacon_mutation_contract import parse_beacon_field_lines


# @beacon[
#   id=beacon-source@SourceSnapshot,
#   slice_labels=carto-fwd-source,agent-kit-vendor,
#   kind=ast,
#   comment=One immutable observation: original UTF-8 bytes and hash with a BOM-free parse view plus exact physical lines/endings and original-byte offsets; no IO or mutation in the record.,
# ]
@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    """One source version; public line numbers are 1-based.

    ``physical_lines`` excludes terminators; ``line_endings`` retains each
    exact terminator (or an empty string at an unterminated EOF). A trailing
    newline does not invent another physical line. ``byte_offsets`` contains
    one original-byte start per physical line, plus the EOF offset. Its first
    element is 3 with a BOM, otherwise 0, including for an empty parse view.

    Consumers needing normalized newlines use ``normalized_text`` while
    retaining the original-byte coordinates for every eventual edit.
    """

    canonical_path: str
    raw_bytes: bytes
    sha256: str
    had_bom: bool
    parse_text: str
    physical_lines: tuple[str, ...]
    line_endings: tuple[str, ...]
    byte_offsets: tuple[int, ...]

    @property
    def normalized_text(self) -> str:
        """The same parse view with CRLF/CR represented as LF, for lexers."""
        return self.parse_text.replace("\r\n", "\n").replace("\r", "\n")

    def byte_offset(self, line: int, column: int = 0) -> int:
        """Translate a valid 1-based physical line / character column to bytes.

        ``column`` is zero-based within the line, not a UTF-8 byte column.
        The end-of-content column addresses the start of that line's ending.
        """
        return self.byte_offsets[line - 1] + len(self.physical_lines[line - 1][:column].encode("utf-8"))


# @beacon[
#   id=beacon-source@source_snapshot_from_bytes,
#   slice_labels=carto-fwd-source,agent-kit-vendor,
#   kind=ast,
#   comment=Builds a source observation entirely in memory from one immutable byte string: strict UTF-8, one leading BOM removed only from the parse view, the same physical CRLF/CR/LF rule used by extracted text views, and original-byte offsets. Decode errors stay typed.,
# ]
def source_snapshot_from_bytes(raw_bytes: bytes, canonical_path: str = "") -> SourceSnapshot:
    """Hash and decode the same bytes; retain their exact line endings and EOF.

    ``canonical_path`` is an already-resolved identity supplied by the caller;
    the pure constructor performs no filesystem lookup. Invalid UTF-8 raises
    ``UnicodeDecodeError`` rather than manufacturing an empty observation.
    Extracted text views share its physical-line splitter, not a second rule.
    """
    raw = bytes(raw_bytes)
    had_bom = raw.startswith(b"\xef\xbb\xbf")
    bom_size = 3 if had_bom else 0
    text = raw[bom_size:].decode("utf-8")
    lines, endings = _physical_source_parts(text)
    offsets = [bom_size]
    for line, ending in zip(lines, endings):
        offsets.append(offsets[-1] + len((line + ending).encode("utf-8")))
    return SourceSnapshot(
        canonical_path=str(canonical_path), raw_bytes=raw,
        sha256=hashlib.sha256(raw).hexdigest(), had_bom=had_bom,
        parse_text=text, physical_lines=tuple(lines),
        line_endings=tuple(endings), byte_offsets=tuple(offsets),
    )


# @beacon[
#   id=beacon-source@read_source_snapshot,
#   slice_labels=carto-fwd-source,agent-kit-vendor,
#   kind=ast,
#   comment=Reads a canonical file once in binary mode and delegates all hashing/decoding/coordinates to the pure snapshot constructor; read/decode errors remain typed and no file bytes or mtime are changed.,
# ]
def read_source_snapshot(path: str | os.PathLike[str]) -> SourceSnapshot:
    """Observe a file once; propagate ordinary typed IO and decoding failures."""
    canonical_path = os.path.realpath(os.fspath(path))
    with open(canonical_path, "rb") as stream:
        raw = stream.read()
    return source_snapshot_from_bytes(raw, canonical_path=canonical_path)


def _physical_source_parts(text: str) -> tuple[list[str], list[str]]:
    """The physical-line rule, also used for extracted in-memory source views."""
    lines: list[str] = []
    endings: list[str] = []
    cursor = 0
    for match in re.finditer(r"\r\n|\r|\n", text):
        lines.append(text[cursor:match.start()])
        endings.append(match.group())
        cursor = match.end()
    if cursor < len(text):
        lines.append(text[cursor:])
        endings.append("")
    return lines, endings


def physical_source_lines(text: str) -> list[str]:
    """Physical lines of a text view; an interior BOM remains ordinary data.

    Whole-file callers use SourceSnapshot to strip the file's leading BOM.
    Extracted sections and Markdown parse buffers must not strip another one.
    """
    return _physical_source_parts(text)[0]


def _source_line_view(lines: list[str]) -> SourceSnapshot:
    """Adapt legacy physical rows without Unicode line splitting or source IO."""
    # Rows may have LF/CRLF endings (readlines) or none (the parser surface).
    text = "".join(line if line.endswith(("\r", "\n")) else line + "\n" for line in lines)
    # A legacy caller may hand us an unpaired surrogate (not valid UTF-8
    # source). Keep that content local/total; binary snapshot IO stays strict.
    return source_snapshot_from_bytes(text.encode("utf-8", errors="replace"))


def _beacon_marker(text: str) -> tuple[str, int] | None:
    if text.startswith("@beacon-close["):
        return "close", len("@beacon-close[")
    if text.startswith("@beacon["):
        return "open", len("@beacon[")
    return None


def _beacon_inline_bracket(text: str) -> int | None:
    """A final unquoted bracket, not brackets embedded in a field's value."""
    quote = ""
    escaped = False
    depth = 0
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote:
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]":
            if depth:
                depth -= 1
            elif not text[index + 1:].strip(" ,\t"):
                return index
    return None


# @beacon[
#   id=beacon-source@_beacon_comment_rows,
#   slice_labels=carto-fwd-source,agent-kit-vendor,
#   kind=ast,
#   comment=Builds physical comment-body evidence with original columns and actual C/HTML wrapper ownership; excludes Markdown fences and bounds missing wrappers without borrowing an independent comment region.,
# ]
def _beacon_comment_rows(snapshot: SourceSnapshot, language: str, start: int, end: int) -> list[dict]:
    """Comment evidence/ownership only; marker and field grammar live elsewhere.

    Later lexical adapters can subtract literal/uncertain ranges. Markdown
    fences already exclude examples here. Incomplete wrappers stop locally at
    a new wrapper, a heading/fence, or a new independently prefixed marker.
    """
    rows = []
    lines = snapshot.physical_lines
    prefix = {"python": "#", "shell": "#", "sh": "#", "yaml": "#", "sql": "--",
              "js": "//", "js_ts": "//", "vue": "//"}.get(language)
    wrapped = ("<!--", "-->", "html") if language == "markdown" else (
        ("/*", "*/", "c") if language in {"js", "js_ts", "vue"} else None)
    active = None
    fence_char, fence_len = "", 0
    for index in range(start - 1, end):
        raw = lines[index]
        stripped = raw.lstrip()
        column = len(raw) - len(stripped)
        fm = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", raw) if language == "markdown" else None
        if active is not None:
            # A new wrapper or definite line-comment marker is not owned by
            # a previous missing wrapper. Reprocess it as a fresh region.
            fresh = stripped.startswith(("<!--",)) if language == "markdown" else stripped.startswith("/*")
            line_marker = prefix and stripped.startswith(prefix) and _beacon_marker(stripped[len(prefix):].lstrip())
            boundary = (language == "markdown" and not active["end_hint"]
                        and (fm or re.match(r"^ {0,3}#{1,6}\s", raw)))
            if fresh or line_marker or boundary:
                active["boundary_line"] = index + 1
                active = None
        if active is None and fm:
            run, tail = fm.groups()
            if not fence_char:
                fence_char, fence_len = run[0], len(run)
            elif run[0] == fence_char and len(run) >= fence_len and not tail.strip():
                fence_char, fence_len = "", 0
            rows.append({"line": index + 1, "text": "", "column": 0, "form": None, "wrapper": None})
            continue
        if active is None and fence_char:
            rows.append({"line": index + 1, "text": "", "column": 0, "form": None, "wrapper": None})
            continue
        if active is None and wrapped and stripped.startswith(wrapped[0]):
            opening, closing, form = wrapped
            end_hint = False
            for later in range(index, end):
                view = lines[later][column + len(opening):] if later == index else lines[later]
                if later != index and view.lstrip().startswith(opening):
                    break
                if closing in view:
                    end_hint = True
                    break
            active = {"form": form, "start_line": index + 1,
                      "start": snapshot.byte_offset(index + 1, column),
                      "open_range": (snapshot.byte_offset(index + 1, column),
                                     snapshot.byte_offset(index + 1, column + len(opening))),
                      "end": None, "end_line": None, "close_range": None,
                      "boundary_line": None, "end_hint": end_hint, "rows": []}
            column += len(opening)
        if active is not None:
            closing = "-->" if active["form"] == "html" else "*/"
            pos = raw.find(closing, column)
            stop = pos if pos >= 0 else len(raw)
            body = raw[column:stop]
            if active["form"] == "c":
                star = re.match(r"\s*\*(?!/)", body)
                if star:
                    column += star.end()
                    body = raw[column:stop]
            trim = len(body) - len(body.lstrip())
            column += trim
            row = {"line": index + 1, "text": body.lstrip().rstrip(), "column": column,
                   "form": active["form"], "wrapper": active}
            rows.append(row)
            active["rows"].append(row)
            if pos >= 0:
                active["end_line"] = index + 1
                active["end"] = snapshot.byte_offset(index + 1, pos + len(closing))
                active["close_range"] = (snapshot.byte_offset(index + 1, pos), active["end"])
                active["suffix"] = raw[pos + len(closing):]
                active = None
            continue
        if prefix and stripped.startswith(prefix):
            # Preserve the established '#'/'-' run sugar and exactly '//'.
            cut = len(stripped) - len(stripped.lstrip(prefix[0])) if prefix in {"#", "--"} else 2
            column += cut
            body = raw[column:]
            column += len(body) - len(body.lstrip())
            rows.append({"line": index + 1, "text": body.strip(), "column": column,
                         "form": "line", "wrapper": None})
        else:
            rows.append({"line": index + 1, "text": stripped, "column": column,
                         "form": None, "wrapper": None})
    return rows


# @beacon[
#   id=beacon-source@_beacon_record,
#   slice_labels=carto-fwd-source,agent-kit-vendor,
#   kind=ast,
#   comment=Collects one bounded open/close record with shared located fields and original-byte ownership; reprocesses neighbours, preserves EOF/incomplete fields and exposes repair candidates rather than inventing a deletion extent.,
# ]
def _beacon_record(snapshot: SourceSnapshot, rows: list[dict], index: int, section: dict) -> tuple[dict, int]:
    """Collect one bounded block, reprocessing a neighbour rather than owning it."""
    first = rows[index]
    marker, marker_size = _beacon_marker(first["text"])
    wrapper = first["wrapper"]
    line = first["line"]
    start_byte = snapshot.byte_offset(line, first["column"])
    opener_range = (start_byte, snapshot.byte_offset(line, first["column"] + marker_size))
    field_rows = []
    bracket_range = None
    end_line = None
    reason = "section_end" if section["end_line"] < len(snapshot.physical_lines) else "eof"
    offending = None
    read_end = opener_range[1]
    cursor = index
    last = index
    while cursor < len(rows):
        row = rows[cursor]
        text = row["text"]
        if cursor != index:
            if row["form"] and _beacon_marker(text):
                reason, offending = "next_opener", row["line"]
                break
            same_region = (row["wrapper"] is wrapper) if wrapper is not None else row["form"] == "line"
            if not same_region and text.strip():
                reason = "wrapper_end" if wrapper and wrapper["end"] is not None else "non_comment_line"
                offending = row["line"]
                break
            if wrapper and row["wrapper"] is not wrapper:
                following = row["wrapper"]
                first_text = next((r["text"] for r in following["rows"] if r["text"]), "") if following else text
                reason = ("wrapper_end" if wrapper["end"] is not None else
                          "next_opener" if _beacon_marker(first_text) else "non_comment_line")
                offending = row["line"]
                break
        content = text[marker_size:].lstrip() if cursor == index else text
        content_column = row["column"] + (len(text) - len(content) if cursor == index else 0)
        bracket_index = _beacon_inline_bracket(content) if cursor == index else (0 if content.startswith("]") else None)
        if bracket_index is not None:
            bracket_range = (snapshot.byte_offset(row["line"], content_column + bracket_index),
                             snapshot.byte_offset(row["line"], content_column + bracket_index + 1))
            content = content[:bracket_index].rstrip()
            end_line, reason = row["line"], "bracket"
        if content:
            field_rows.append({"text": content, "line": row["line"], "column": content_column,
                               "byte_range": (snapshot.byte_offset(row["line"], content_column),
                                              snapshot.byte_offset(row["line"], content_column + len(content))),
                               "inline": cursor == index})
        read_end = bracket_range[1] if bracket_range else snapshot.byte_offset(row["line"], row["column"] + len(text))
        last = cursor
        cursor += 1
        if bracket_range:
            break
        if wrapper and wrapper["end_line"] == row["line"]:
            reason, offending = "wrapper_end", row["line"]
            break
    occurrences, findings = [], []
    fields = parse_beacon_field_lines(field_rows, occurrences=occurrences, diagnostics=findings)
    ids = [v["value"] for v in occurrences if v["key"] == "id"]
    id_conflict = len(set(ids)) > 1
    wrapper_complete = wrapper is None or wrapper["end"] is not None
    # A distant HTML arrow is not a delimiter owned by this metadata. Only
    # blank gaps to the wrapper's end give a dedicated comment ownership.
    dedicated = True
    wrapper_range = None
    if wrapper:
        before = [r["text"] for r in wrapper["rows"] if r["line"] < line]
        after = [r["text"] for r in wrapper["rows"] if r["line"] > (end_line or rows[last]["line"])]
        end_row = rows[last]
        tail = ""
        if bracket_range and end_row["line"] == end_line:
            raw = snapshot.physical_lines[end_line - 1]
            tail = snapshot.raw_bytes[bracket_range[1]:snapshot.byte_offset(end_line, len(raw))].decode("utf-8")
            closing = "-->" if wrapper["form"] == "html" else "*/"
            tail = tail.split(closing, 1)[0].strip(" ,\t")
        dedicated = not any(v.strip() for v in before + after) and not tail
        if wrapper["form"] == "html" and any(re.match(r"^(?:#{1,6}\s|`{3,}|~{3,})", v) for v in after):
            wrapper_complete = False
            findings.append({"code": "wrapper_ownership_ambiguity", "line": line,
                             "wrapper_end_candidate": wrapper["close_range"],
                             "metadata_end_candidate": read_end})
        if wrapper_complete:
            wrapper_range = (wrapper["start"], wrapper["end"])
        elif bracket_range:
            findings.append({"code": "missing_wrapper", "line": line})
    complete = bracket_range is not None and wrapper_complete
    if not bracket_range:
        findings.append({"code": "missing_bracket", "line": line, "terminated_by": reason,
                         "offending_line": offending})
    write_ranges = None
    whole_line_extent = None
    if complete and not id_conflict and not any(f["code"] == "inline_field_ambiguity" for f in findings):
        owned = wrapper_range if wrapper and dedicated else (start_byte, read_end)
        write_ranges = [owned]
        first_line = wrapper["start_line"] if wrapper and dedicated else line
        last_line = wrapper["end_line"] if wrapper and dedicated else end_line
        right = snapshot.physical_lines[last_line - 1]
        line_start = snapshot.byte_offsets[first_line - 1]
        content_end = snapshot.byte_offset(last_line, len(right))
        prefix_bytes = snapshot.raw_bytes[line_start:owned[0]]
        suffix_bytes = snapshot.raw_bytes[owned[1]:content_end]
        # Line-comment sugar is part of its own whole-line write ownership.
        if not wrapper:
            whole_line_extent = (first_line - 1, last_line - 1)
            write_ranges = [(line_start, snapshot.byte_offsets[last_line])]
        elif not prefix_bytes.strip() and not suffix_bytes.strip() and dedicated:
            whole_line_extent = (first_line - 1, last_line - 1)
            write_ranges = [(line_start, snapshot.byte_offsets[last_line])]
    kind = (fields.get("kind") or "span").strip().lower() or "span"
    # The missing-bracket finding is structural; it does not itself make a
    # one-line-field-only repair ambiguous.
    clean_repair = (not bracket_range and not wrapper and bool(fields.get("id")) and bool(fields.get("kind"))
                    and kind in {"ast", "span"} and not id_conflict
                    and all(f["code"] == "missing_bracket" or (f["code"] == "duplicate_field" and not f["conflicting"])
                            for f in findings))
    return {
        "marker": marker, "comment_form": first["form"], "line": line, "end_line": end_line,
        "read_end_line": rows[last]["line"], "read_end": read_end,
        "opener_range": opener_range, "field_ranges": [f["byte_range"] for f in field_rows],
        "bracket_range": bracket_range, "wrapper_range": wrapper_range,
        "wrapper_open_range": wrapper["open_range"] if wrapper else None,
        "wrapper_close_range": wrapper["close_range"] if wrapper else None,
        "wrapper_dedicated": dedicated, "complete": complete, "write_ranges": write_ranges,
        "line_extent": whole_line_extent, "terminated_by": reason, "offending_line": offending,
        "fields": fields, "field_texts": [f["text"] for f in field_rows], "occurrences": occurrences,
        "id_conflicting": id_conflict, "literal_certainty": "comment", "diagnostics": findings,
        "section": dict(section), "repair_unambiguous": clean_repair,
        "repair_candidates": {"body_end": read_end, "field_end": field_rows[-1]["byte_range"][1] if field_rows else opener_range[1]},
        "pair_state": "unpaired", "closed": False, "close_line": None, "pair_candidates": [],
        "inner_range": None, "inner_lines": None,
    }, cursor


# @beacon[
#   id=beacon-source@_pair_beacon_records,
#   slice_labels=carto-fwd-source,agent-kit-vendor,
#   kind=ast,
#   comment=Processes every complete exact-id close once within its section; pairs distinct interleaved/nested spans, preserves empty/open-only ranges and retains ambiguous candidate relations without guessing a destructive target.,
# ]
def _pair_beacon_records(records: list[dict], snapshot: SourceSnapshot, section: dict) -> None:
    """Pair each complete exact-id close once; retain ambiguous candidate edges."""
    pending: dict[str, list[dict]] = {}
    for record in records:
        bid = record["fields"].get("id")
        if record["marker"] == "open":
            if (record["fields"].get("kind") or "span").strip().lower() != "span" or not bid:
                continue
            record["pair_state"] = "ambiguous" if record["id_conflicting"] else "open_only"
            if not record["id_conflicting"]:
                pending.setdefault(bid, []).append(record)
            continue
        if not record["complete"] or record["id_conflicting"] or not bid:
            record["pair_state"] = "incomplete" if not record["complete"] else "ambiguous"
            continue
        candidates = pending.get(bid, [])
        if len(candidates) == 1:
            opening = candidates[0]
            opening["closed"], opening["pair_state"] = True, "closed"
            opening["close_line"] = record["line"]
            record["pair_state"] = "matched"
            record["opener_line"] = opening["line"]
            a = (snapshot.byte_offsets[opening["line_extent"][1] + 1] if opening["line_extent"]
                 else opening["wrapper_range"][1] if opening["wrapper_range"] else opening["read_end"])
            b = (snapshot.byte_offsets[record["line_extent"][0]] if record["line_extent"]
                 else record["wrapper_range"][0] if record["wrapper_range"] else record["opener_range"][0])
            opening["inner_range"] = (a, b)
            opening["inner_lines"] = (opening["line_extent"][1] + 2 if opening["line_extent"] else opening["read_end_line"] + 1,
                                      record["line_extent"][0] if record["line_extent"] else record["line"] - 1)
            pending[bid] = []
        elif candidates:
            record["pair_state"] = "ambiguous"
            record["pair_candidates"] = [r["line"] for r in candidates]
            for opening in candidates:
                opening["pair_state"] = "ambiguous"
                opening["pair_candidates"].append(record["line"])
                opening["write_ranges"] = opening["line_extent"] = None
            record["write_ranges"] = record["line_extent"] = None
        else:
            record["pair_state"] = "orphan"
    for record in records:
        if record["pair_state"] == "open_only":
            a = (snapshot.byte_offsets[record["line_extent"][1] + 1] if record["line_extent"]
                 else record["wrapper_range"][1] if record["wrapper_range"] else record["read_end"])
            b = snapshot.byte_offsets[section["end_line"]]
            record["inner_range"] = (a, b)
            record["inner_lines"] = (record["line_extent"][1] + 2 if record["line_extent"] else record["read_end_line"] + 1,
                                      section["end_line"])


# @beacon[
#   id=beacon-source@scan_beacon_structure,
#   slice_labels=carto-fwd-source,agent-kit-vendor,
#   kind=ast,
#   comment=Single in-memory structural authority: bounded comment-owned open/close records with original-byte fields/wrappers and incomplete read data; stop locally and pair complete exact ids once, retaining ambiguity candidates without a file-wide gate.,
# ]
def scan_beacon_structure(
    snapshot: SourceSnapshot, language: str, *, evidence: list | None = None,
    section_type: str | None = None, section_start: int = 1, section_end: int | None = None,
) -> list[dict]:
    """Return bounded records; no IO, syntax prerequisite or content exceptions.

    ``evidence`` contains half-open original-byte ranges with certainty literal
    or uncertain. Adapters supply language lexical evidence, not block grammar.
    Section coordinates are absolute physical lines in the supplied snapshot.
    """
    end = len(snapshot.physical_lines) if section_end is None else min(section_end, len(snapshot.physical_lines))
    start = max(1, section_start)
    section = {"type": section_type or language, "start_line": start, "end_line": end}
    rows = _beacon_comment_rows(snapshot, language, start, end)
    records = []
    index = 0
    while index < len(rows):
        row = rows[index]
        if row["form"] and _beacon_marker(row["text"]):
            offset = snapshot.byte_offset(row["line"], row["column"])
            certainty = next((r.get("certainty") for r in evidence or () if r["start"] <= offset < r["end"]), "comment")
            if certainty == "literal":
                index += 1
                continue
            record, index = _beacon_record(snapshot, rows, index, section)
            record["literal_certainty"] = certainty
            if certainty == "uncertain":
                record["write_ranges"] = record["line_extent"] = None
                record["diagnostics"].append({"code": "lexical_uncertainty", "line": record["line"]})
            records.append(record)
        else:
            index += 1
    _pair_beacon_records(records, snapshot, section)
    return records
