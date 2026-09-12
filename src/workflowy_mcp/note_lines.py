"""Pure node-as-a-file line domain and grep presentation.

Inputs are already SEMANTIC notes. Live callers decode once at acquisition;
canonical CacheView callers must NOT decode again. No cache, transport,
render/composer, filesystem, or mutation authority lives here.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence

from .mcp_api_registry import OperationValidationError


# @beacon[
#   id=note-lines@split,
#   slice_labels=nexus--mcp-api,nexus--architecture,nexus--note-sessions,
#   kind=ast,
#   comment=ONE semantic note line authority for windowed reads and grep (and future range extraction). Normalize CRLF/CR to LF then splitlines; empty text has zero lines and a final terminator creates no phantom line. No decoding or I/O here; callers acquire semantic text through the existing live decoder or pinned canonical cache.
# ]
def split_note_lines(note: str) -> list[str]:
    """Return the canonical logical lines; never strip content within a line."""
    return note.replace("\r\n", "\n").replace("\r", "\n").splitlines()


def validate_line_integer(value: int, name: str, minimum: int, maximum: int | None = None) -> None:
    """Bounds are checked here: the family schema validator checks types only."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise OperationValidationError("invalid_parameter_type", f"{name} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        bounds = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise OperationValidationError("invalid_parameter_value", f"{name} must be {bounds}")


def format_note_lines(
    lines: Sequence[str], *, start_line: int = 1, matched_lines: set[int] | None = None,
    width: int | None = None,
) -> str:
    """ONE numbered-row format; grep adds a separate two-column hit marker.

    Unmarked reads: ``42 | text``. Grep: ``> 42 | hit`` / ``  42 | context``.
    The line-number field fits the largest displayed number, never a fixed
    width. Prefixes are presentation only, never mutation input.
    """
    if not lines:
        return ""
    width = width or len(str(start_line + len(lines) - 1))
    rows = []
    for number, line in enumerate(lines, start_line):
        marker = "" if matched_lines is None else ("> " if number in matched_lines else "  ")
        rows.append(f"{marker}{number:>{width}} | {line}")
    return "\n".join(rows)


def compile_note_query(query: str, *, is_regex: bool, case_sensitive: bool) -> Callable[[str], bool]:
    """Literal or Python regex, applied independently to EACH logical line.

    This is not Lightning Rod's smart/Boolean grammar. Whitespace is valid
    literal search text; only the empty string is rejected. One line counts
    once even when it contains several hits. Regex anchors are line-local.
    """
    if not isinstance(query, str):
        raise OperationValidationError("invalid_parameter_type", "query must be a string")
    if not query:
        raise OperationValidationError("invalid_query", "query must not be empty")
    try:
        pattern = re.compile(query if is_regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
    except re.error as exc:
        raise OperationValidationError("invalid_query", f"Invalid regular expression: {exc}") from exc
    return lambda line: pattern.search(line) is not None


def compile_note_name_filter(name_filter: str | None) -> Callable[[str], bool]:
    """Case-insensitive substring, or whole-title glob with only * and ?.

    Brackets stay literal so ``[ap:*`` filters AP-bearing titles naturally;
    there is no shell character-class or Lightning Rod Boolean grammar.
    """
    if name_filter is None:
        return lambda name: True
    if not isinstance(name_filter, str) or not name_filter:
        raise OperationValidationError("invalid_parameter_value", "name_filter must be a non-empty string")
    if "*" not in name_filter and "?" not in name_filter:
        folded = name_filter.casefold()
        return lambda name: folded in name.casefold()
    expression = re.escape(name_filter).replace(r"\*", ".*").replace(r"\?", ".")
    pattern = re.compile(expression, re.IGNORECASE | re.DOTALL)
    return lambda name: pattern.fullmatch(name) is not None


# @beacon[
#   id=note-lines@grep,
#   slice_labels=nexus--mcp-api,nexus--architecture,nexus--note-sessions,
#   kind=ast,
#   comment=Pure bounded grep report over semantic (uuid, title, note) documents. One global matched-line cap with one-hit lookahead for truthful truncation; context windows merge so each displayed line occurs once per node. Uses the shared split/number formatter, no tree composer and no I/O.
# ]
def search_note_documents(
    documents: Iterable[tuple[str, str, str]], matches: Callable[[str], bool], *,
    context_lines: int, max_matches: int,
) -> str:
    """Group matches by full UUID/title in document order; never return a tree.

    Stop after the first extra matching line, rather than scanning all notes
    merely to compute a total. A truncation footer makes that limit explicit.
    """
    groups: list[tuple[str, str, list[str], list[int]]] = []
    total = 0
    truncated = False
    for node_id, name, note in documents:
        lines = split_note_lines(note)
        hits: list[int] = []
        for number, line in enumerate(lines, 1):
            if not matches(line):
                continue
            if total == max_matches:
                truncated = True
                break
            hits.append(number)
            total += 1
        if hits:
            groups.append((node_id, name, lines, hits))
        if truncated:
            break

    if not groups:
        return "No matching note lines."
    sections = []
    for node_id, name, lines, hits in groups:
        windows: list[tuple[int, int]] = []
        for number in hits:
            start, end = max(1, number - context_lines), min(len(lines), number + context_lines)
            if windows and start <= windows[-1][1] + 1:
                windows[-1] = (windows[-1][0], max(end, windows[-1][1]))
            else:
                windows.append((start, end))
        width = len(str(windows[-1][1]))
        marked = set(hits)
        blocks = []
        for start, end in windows:
            included = [str(number) for number in hits if start <= number <= end]
            label = "Line" if len(included) == 1 else "Lines"
            blocks.append(
                f"{label} {', '.join(included)}:\n"
                + format_note_lines(lines[start - 1:end], start_line=start, matched_lines=marked, width=width)
            )
        sections.append(
            f"Matched {len(hits)} lines in {node_id} {json.dumps(name, ensure_ascii=False)}:\n\n"
            + "\n\n...\n\n".join(blocks)
        )
    if truncated:
        sections.append(f"Truncated at max_matches={max_matches}; additional matching lines exist. Narrow the scope/query or raise max_matches (maximum 200).")
    return "\n\n".join(sections)
