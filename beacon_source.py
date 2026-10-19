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


# @beacon[
#   id=beacon-source@SourceSnapshot,
#   slice_labels=carto-fwd-source,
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
#   slice_labels=carto-fwd-source,
#   kind=ast,
#   comment=Builds a source observation entirely in memory from one immutable byte string: strict UTF-8, one leading BOM removed only from the parse view, physical CRLF/CR/LF lines and original-byte offsets. Decode errors stay typed.,
# ]
def source_snapshot_from_bytes(raw_bytes: bytes, canonical_path: str = "") -> SourceSnapshot:
    """Hash and decode the same bytes; retain their exact line endings and EOF.

    ``canonical_path`` is an already-resolved identity supplied by the caller;
    the pure constructor performs no filesystem lookup. Invalid UTF-8 raises
    ``UnicodeDecodeError`` rather than manufacturing an empty observation.
    """
    raw = bytes(raw_bytes)
    had_bom = raw.startswith(b"\xef\xbb\xbf")
    bom_size = 3 if had_bom else 0
    text = raw[bom_size:].decode("utf-8")
    lines: list[str] = []
    endings: list[str] = []
    offsets = [bom_size]
    cursor = 0
    for match in re.finditer(r"\r\n|\r|\n", text):
        line = text[cursor:match.start()]
        ending = match.group()
        lines.append(line)
        endings.append(ending)
        offsets.append(offsets[-1] + len((line + ending).encode("utf-8")))
        cursor = match.end()
    if cursor < len(text):
        lines.append(text[cursor:])
        endings.append("")
        offsets.append(len(raw))
    return SourceSnapshot(
        canonical_path=str(canonical_path), raw_bytes=raw,
        sha256=hashlib.sha256(raw).hexdigest(), had_bom=had_bom,
        parse_text=text, physical_lines=tuple(lines),
        line_endings=tuple(endings), byte_offsets=tuple(offsets),
    )


# @beacon[
#   id=beacon-source@read_source_snapshot,
#   slice_labels=carto-fwd-source,
#   kind=ast,
#   comment=Reads a canonical file once in binary mode and delegates all hashing/decoding/coordinates to the pure snapshot constructor; read/decode errors remain typed and no file bytes or mtime are changed.,
# ]
def read_source_snapshot(path: str | os.PathLike[str]) -> SourceSnapshot:
    """Observe a file once; propagate ordinary typed IO and decoding failures."""
    canonical_path = os.path.realpath(os.fspath(path))
    with open(canonical_path, "rb") as stream:
        raw = stream.read()
    return source_snapshot_from_bytes(raw, canonical_path=canonical_path)
