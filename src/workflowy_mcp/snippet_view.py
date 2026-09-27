"""Pure snippet view: the numbered, length-guarded ``beacon.snippet`` output.

ONE normalizer and ONE renderer for the agent-facing snippet view. They read
only the client's snippet result dict (the internal carrier of the engine's
live disk read) and pure parameter mappings. No I/O, no caching, no transport;
numbered rows are produced only by ``note_lines.format_note_lines`` — the same
formatter ``node.read`` uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .mcp_api_registry import OperationValidationError
from .note_lines import format_note_lines, validate_line_integer

DEFAULT_MAX_LINES = 64
BYTES_PER_TOKEN_ESTIMATE = 3


@dataclass(frozen=True)
class SnippetViewOptions:
    """The validated view knobs for one ``beacon.snippet`` render."""

    numbering: str
    coordinates: str
    start_line: int | None
    end_line: int | None
    limit: int | None
    context: int
    max_lines: int
    size_only: bool


# @beacon[
#   id=snippet-view@normalize,
#   slice_labels=nexus--mcp-api,ra-read-text-snippet,
#   kind=ast,
#   comment=THE one snippet-view normalizer: validates and defaults the beacon.snippet view knobs (numbering, coordinates, explicit window, context, max_lines guard, size_only) into one frozen SnippetViewOptions; pure, no I/O.
# ]
def normalize_snippet_view_params(params: Mapping[str, Any]) -> SnippetViewOptions:
    """Validate and default the ``beacon.snippet`` view parameters."""
    numbering = params.get("numbering") or "file"
    if numbering not in ("file", "relative", "none"):
        raise OperationValidationError(
            "invalid_enum_value",
            "numbering must be one of: file, relative, none",
        )
    coordinates = params.get("coordinates") or (
        "relative" if numbering == "relative" else "file"
    )
    if coordinates not in ("file", "relative"):
        raise OperationValidationError(
            "invalid_enum_value",
            "coordinates must be one of: file, relative",
        )

    start_line = params.get("start_line")
    end_line = params.get("end_line")
    for name, value in (("start_line", start_line), ("end_line", end_line)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise OperationValidationError(
                "invalid_parameter_type", f"{name} must be an integer"
            )
        if coordinates == "file":
            validate_line_integer(value, name, 1)

    limit = params.get("limit")
    if limit is not None:
        validate_line_integer(limit, "limit", 1)

    context = params.get("context", 0)
    validate_line_integer(context, "context", 0)

    max_lines = params.get("max_lines", DEFAULT_MAX_LINES)
    validate_line_integer(max_lines, "max_lines", 0)

    size_only = params.get("size_only", False)
    if not isinstance(size_only, bool):
        raise OperationValidationError(
            "invalid_parameter_type", "size_only must be a boolean"
        )

    if end_line is not None and limit is not None:
        raise OperationValidationError(
            "invalid_parameter_combination",
            "pass end_line or limit, not both",
        )
    if size_only and any(value is not None for value in (start_line, end_line, limit)):
        raise OperationValidationError(
            "invalid_parameter_combination",
            "size_only cannot be combined with start_line, end_line, or limit",
        )
    if start_line is not None and end_line is not None and end_line < start_line:
        raise OperationValidationError(
            "invalid_parameter_value",
            "end_line must be >= start_line",
        )

    return SnippetViewOptions(
        numbering=numbering,
        coordinates=coordinates,
        start_line=start_line,
        end_line=end_line,
        limit=limit,
        context=context,
        max_lines=max_lines,
        size_only=size_only,
    )


# @beacon[
#   id=snippet-view@render,
#   slice_labels=nexus--mcp-api,ra-read-text-snippet,
#   kind=ast,
#   comment=THE one snippet-view renderer: numbers the engine's live lines like node.read through note_lines.format_note_lines under a one-line size header, applies the head+tail max_lines guard with ONE elision row naming the hidden range, and honors explicit start_line/end_line/limit windows in file or symbol-relative coordinates; pure, no I/O, never re-reads the file.
# ]
def render_snippet_view(result: Mapping[str, Any], options: SnippetViewOptions) -> str:
    """Render the client snippet dict into the agent-facing snippet view.

    Reads exactly the carrier keys ``file_lines``, ``core_start_line``,
    ``core_end_line`` and ``file_path``; a missing or wrongly-typed key raises
    ``KeyError``/``TypeError`` (the caller maps that to ``source_read_failed``).
    An explicit window outside the file raises ``OperationValidationError``.
    """
    file_lines = result["file_lines"]
    core_start_line = result["core_start_line"]
    core_end_line = result["core_end_line"]
    file_path = result["file_path"]
    total_lines = len(file_lines)

    if total_lines == 0:
        if options.numbering == "none" and not options.size_only:
            return ""
        return f"[snippet: {file_path} | empty file]"

    span_start = min(max(1, int(core_start_line)), total_lines)
    span_end = min(max(span_start, int(core_end_line)), total_lines)
    span_length = span_end - span_start + 1

    def to_file(value: int) -> int:
        return span_start - 1 + value if options.coordinates == "relative" else value

    def display(file_line: int) -> int:
        return (
            file_line - span_start + 1
            if options.numbering == "relative"
            else file_line
        )

    def hint_value(file_line: int) -> int:
        # The inverse of to_file: express a file line back in the window's
        # coordinate system, so the elision hint is valid when passed back
        # with the same options.
        return (
            file_line - span_start + 1
            if options.coordinates == "relative"
            else file_line
        )

    explicit = (
        options.start_line is not None
        or options.end_line is not None
        or options.limit is not None
    )
    if options.start_line is not None or options.end_line is not None:
        window_start = (
            to_file(options.start_line) if options.start_line is not None else span_start
        )
        if options.end_line is not None:
            window_end = to_file(options.end_line)
        elif options.limit is not None:
            window_end = window_start + options.limit - 1
        else:
            window_end = max(window_start, span_end)
    elif options.limit is not None:
        window_start = span_start
        window_end = min(span_end, span_start + options.limit - 1)
    else:
        window_start, window_end = span_start, span_end

    if window_start > total_lines:
        raise OperationValidationError(
            "invalid_parameter_value",
            f"start_line is past the end of the file ({total_lines} lines)",
        )
    if window_end < 1:
        raise OperationValidationError(
            "invalid_parameter_value",
            "the window ends above line 1",
        )
    if window_end < window_start:
        raise OperationValidationError(
            "invalid_parameter_value",
            "end_line must be >= start_line",
        )
    window_start = max(1, window_start)
    window_end = min(total_lines, window_end)

    guarded = (
        not explicit
        and options.max_lines > 0
        and span_length > options.max_lines
    )
    if guarded:
        tail = options.max_lines // 4
        head = options.max_lines - tail
        elided_start = span_start + head
        elided_end = span_end - tail
        elided_count = span_length - options.max_lines
        runs = [
            (max(1, span_start - options.context), span_start + head - 1),
            (span_end - tail + 1, min(total_lines, span_end + options.context)),
        ]
        runs = [(start, end) for start, end in runs if start <= end]
    else:
        elided_start = elided_end = elided_count = 0
        head = tail = 0
        runs = [
            (
                max(1, window_start - options.context),
                min(total_lines, window_end + options.context),
            )
        ]

    byte_count = sum(
        len(line.encode("utf-8")) + 1 for line in file_lines[span_start - 1 : span_end]
    )
    token_estimate = -(-byte_count // BYTES_PER_TOKEN_ESTIMATE)
    header = (
        f"[snippet: {file_path} | lines {span_start}-{span_end} of {total_lines} | "
        f"{span_length} lines, {byte_count} bytes, ~{token_estimate} tokens]"
    )
    if options.numbering == "relative":
        header = header[:-1] + f" | relative 1 = line {span_start}]"

    if options.size_only:
        return header

    displayed_numbers = [
        number
        for run_start, run_end in runs
        for number in range(display(run_start), display(run_end) + 1)
    ]
    width = max((len(str(number)) for number in displayed_numbers), default=1)
    if guarded:
        width = max(width, 3)

    pieces: list[str] = []
    for index, (run_start, run_end) in enumerate(runs):
        if guarded and index == 1:
            sentence = (
                f"... {elided_count} lines not shown "
                f"({display(elided_start)}-{display(elided_end)}); "
                f"read them with start_line={hint_value(elided_start)}, "
                f"end_line={hint_value(elided_end)}"
            )
            if options.numbering == "none":
                pieces.append(sentence)
            else:
                pieces.append(f"{'...':>{width}} | {sentence}")
        if options.numbering == "none":
            pieces.append("\n".join(file_lines[run_start - 1 : run_end]))
        else:
            pieces.append(
                format_note_lines(
                    file_lines[run_start - 1 : run_end],
                    start_line=display(run_start),
                    width=width,
                )
            )

    if options.numbering == "none":
        return "\n".join(pieces)
    return header + "\n" + "\n".join(pieces)
