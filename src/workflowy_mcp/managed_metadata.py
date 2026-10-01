"""THE ONE managed-metadata inventory for Workflowy notes and names.

Dan's to-do [ap:BNNUZ4]: one place owns the list of metadata blocks the
system writes into Workflowy notes or names, treated as MANAGED DATA, so a
mutation verb can consult it before it writes. First consumer:
``anchor.point.promote`` -- a node whose note carries a recognised block
still moves/copies, but the provenance trail line (``'↩ moved from …'`` /
``'↩ derived from …'``) is SKIPPED and the ledger row's ``info`` field says
so, so the system never prepends prose to its own machine-readable blocks.

Three queries over one registry (deterministic order = the registry order):

- ``detect_managed_metadata(note, name=…)`` -- the first matching kind of
  ANY guard: the general "is this managed data, and as what" answer.
- ``detect_trail_skip_metadata(note, name=…)`` -- the SKIP-TRAIL kinds only:
  point.promote's question (its mapped-node refusal has already run by then).
- ``first_refuse_guard_hit(first_line)`` -- the REFUSE-MAPPED first-line
  kinds only: the text behind ``server._promote_mapped_metadata_reason``'s
  refusal detail (byte-identical: the same prefixes the old
  ``_PROMOTE_MAPPED_METADATA_RE`` always matched).

Guards:

- ``refuse_mapped`` -- orphaned Cartographer metadata on line 1; the node
  itself is mapped material ("disk is truth") and promote REFUSES it.
- ``skip_trail`` -- machine-managed content the system writes and re-reads;
  the node may move, but its bytes must not gain a trail line.

Format ownership: the skip-trail detectors RECOGNISE formats parsed
elsewhere -- opencode-companion scripts (``registry_from_note`` /
``extract_yaml_block`` for ``program_interface``, ``standing_*_from_note`` /
``seats_from_note`` / ``cast_from_note`` for the StageConfiguration,
``summarize_state`` for ConductorState, ``parse_manifest`` for seat-base
manifest lines, ``oc_sessions`` ``SNAPSHOT_PREFIX``/``SHELF_SNAPSHOT_PREFIX``
for snapshot nodes), and the daemon's own estate payload parser
(``glimpse_estate_payload.extract_estate_json_candidates``). The detectors
are deliberately recognition-only (fence/key/line shapes), never full
parsers: a managed verdict must not depend on the block parsing cleanly.
Detection is biased toward recall on purpose -- a false "managed" only
skips a trail line (the provenance lives on in the ledger row), while a
miss would prepend prose to a managed note.

Documented-but-structural kinds (no detector here): a Cartographer-mapped
FILE/FOLDER/AST node is ``cartographer_mapped_node`` data detected by the
ancestor walk (``_classify_node_map_state``), not by note content -- promote
keeps that refusal. An orphaned ``@beacon[`` first line is related residue
but is neither refused nor skip-trail today (no behaviour change here).

Pure functions; no I/O. The ``ledger`` detector lazily imports the repo-root
``nexus_map_codebase.split_name_and_tags`` (the ONE trailing-tag splitter,
the same lazy pattern the anchor policy uses).
"""
from __future__ import annotations

import re
from typing import Any, Callable, NamedTuple, Optional

__all__ = [
    "ManagedMetadataKind",
    "detect_managed_metadata",
    "detect_trail_skip_metadata",
    "first_refuse_guard_hit",
]


# ---------------------------------------------------------------------------
# Detectors -- one pure function per kind. Each takes (note, name) in SEMANTIC
# form (wire-decoded; the caller owns the decode) and returns a Boolean.
# ---------------------------------------------------------------------------

# Orphaned Cartographer metadata on line 1 of a note (F12+4 residue whose
# mapped ancestor is gone). The ancestor walk (_classify_node_map_state) is
# the real test; this prefix set is belt-and-suspenders. Byte-identical to
# the retired server regex ``^(AST_QUALNAME:|MD_PATH:|BEACON \()``.
_REFUSE_FIRST_LINE_RE = re.compile(r"^(AST_QUALNAME:|MD_PATH:|BEACON \()")

_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.S)

_PI_KEY_RE = re.compile(r"^\s*program_interface\s*:", re.M)
_PI_BARE_RE = re.compile(r"^program_interface\s*:\s*\n((?:[ \t]+.*\n?)+)", re.M)

_STAGE_CFG_KEY_RE = re.compile(
    r"^\s*(standing_[a-z_]+|required_conductor_worker_clauses|seats|cast)\s*:", re.M
)

_CONDUCTOR_STATE_KEY_RE = re.compile(r"^\s*(pending_halt|next_step|in_flight)\s*:", re.M)
_CONDUCTOR_STATE_STAGE_RE = re.compile(r"^\s*stage\s*:", re.M)
_CONDUCTOR_STATE_VERSION_RE = re.compile(r"^\s*version\s*:", re.M)

_DISPATCH_FENCED_RE = re.compile(r"^\s*dispatch\s*:", re.M)
_DISPATCH_BARE_RE = re.compile(r"^dispatch\s*:\s*$", re.M)

_SEAT_MANIFEST_LINE_RE = re.compile(r"^(?:map|skyview)\s+\[ap:", re.M)

# oc_sessions.py: SNAPSHOT_PREFIX / SHELF_SNAPSHOT_PREFIX. The legacy
# unmarked snapshot names it also deletes are unrecognisable by design.
_SNAPSHOT_PREFIXES = ("📸 Snapshot ·", "📸 Shelf Snapshot ·")

_LEDGER_TAG = "#prog-ledger"

# A decoded JSON value counts as an estate payload when it is shaped like
# one: a mapping carrying an estate/parcel/settings key, or a non-empty list
# of mappings at least one of which does. A bare JSON *string* (the
# one-group-name shorthand) is deliberately NOT detected -- too generic.
_ESTATE_PARCEL_KEYS = frozenset({
    "handle", "dock", "group", "tags", "root", "symbols", "node", "subtree",
    "spec", "ref", "lens", "descend", "alias", "title", "entries",
})


def _fences(note: str) -> list[str]:
    return [m.group(1) for m in _FENCE_RE.finditer(note or "")]


def _first_line_startswith(prefixes: tuple[str, ...]) -> Callable[[str, Optional[str]], bool]:
    """One refuse-kind detector per prefix (so the returned KIND is exact);
    together the three cover exactly the retired combined regex's first line."""

    def _detect(note: str, name: Optional[str]) -> bool:
        lines = (note or "").splitlines()
        first = lines[0] if lines else ""
        return first.startswith(prefixes)

    return _detect


def _detect_program_interface(note: str, name: Optional[str]) -> bool:
    text = note or ""
    for body in _fences(text):
        if _PI_KEY_RE.search(body):
            return True
    # Bare form (no fence): the key line followed by an indented block --
    # extract_yaml_block's bare grammar.
    return _PI_BARE_RE.search(text) is not None


def _detect_stage_configuration(note: str, name: Optional[str]) -> bool:
    return any(_STAGE_CFG_KEY_RE.search(body) for body in _fences(note or ""))


def _detect_conductor_state(note: str, name: Optional[str]) -> bool:
    for body in _fences(note or ""):
        if _CONDUCTOR_STATE_KEY_RE.search(body):
            return True
        if _CONDUCTOR_STATE_STAGE_RE.search(body) and _CONDUCTOR_STATE_VERSION_RE.search(body):
            return True
    return False


def _detect_dispatch_block(note: str, name: Optional[str]) -> bool:
    text = note or ""
    if _DISPATCH_BARE_RE.search(text):
        return True
    return any(_DISPATCH_FENCED_RE.search(body) for body in _fences(text))


def _looks_like_estate_payload(parsed: Any) -> bool:
    if isinstance(parsed, dict):
        return any(key in _ESTATE_PARCEL_KEYS for key in parsed)
    if isinstance(parsed, list) and parsed:
        return all(isinstance(entry, dict) for entry in parsed) and any(
            any(key in _ESTATE_PARCEL_KEYS for key in entry) for entry in parsed
        )
    return False


def _detect_estate_payload(note: str, name: Optional[str]) -> bool:
    from .glimpse_estate_payload import (  # noqa: PLC0415 -- local: keeps this module import-light
        _json_loads_tolerant,
        extract_estate_json_candidates,
    )

    for _label, candidate in extract_estate_json_candidates(note or ""):
        try:
            parsed = _json_loads_tolerant(candidate)
        except Exception:  # noqa: BLE001 -- an unparseable candidate is simply not an estate
            continue
        if _looks_like_estate_payload(parsed):
            return True
    return False


def _detect_seat_manifest(note: str, name: Optional[str]) -> bool:
    return _SEAT_MANIFEST_LINE_RE.search(note or "") is not None


def _detect_snapshot_node(note: str, name: Optional[str]) -> bool:
    subject = (name or "").strip()
    return subject.startswith(_SNAPSHOT_PREFIXES)


def _detect_ledger(note: str, name: Optional[str]) -> bool:
    if not name:
        return False
    try:
        from nexus_map_codebase import split_name_and_tags  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover -- the repo-root module is always present here
        return _LEDGER_TAG in name
    _base, name_tags = split_name_and_tags(name)
    return _LEDGER_TAG in name_tags


# ---------------------------------------------------------------------------
# The registry -- one row per managed kind, in deterministic query order.
# ``owner`` names the component that PARSES the block for real (documentation,
# not a dependency). ``cartographer_mapped_node`` has no detector: it is
# structural (the ancestor walk), documented here so the inventory is complete.
# ---------------------------------------------------------------------------


class ManagedMetadataKind(NamedTuple):
    kind: str
    guard: str  # "refuse_mapped" | "skip_trail" | "structural"
    zone: str  # "first_line" | "note" | "name" | "structural"
    detect: Optional[Callable[[str, Optional[str]], bool]]
    owner: str


_KINDS: tuple[ManagedMetadataKind, ...] = (
    ManagedMetadataKind(
        "ast_header", "refuse_mapped", "first_line", _first_line_startswith(("AST_QUALNAME:",)),
        "Cartographer AST-node metadata (AST_QUALNAME:) -- refusal shared with "
        "server._promote_mapped_metadata_reason / _classify_node_map_state",
    ),
    ManagedMetadataKind(
        "md_path_header", "refuse_mapped", "first_line", _first_line_startswith(("MD_PATH:",)),
        "Markdown file dummy block (MD_PATH:) -- refusal shared with "
        "server._promote_mapped_metadata_reason / _classify_node_map_state",
    ),
    ManagedMetadataKind(
        "beacon_block", "refuse_mapped", "first_line", _first_line_startswith(("BEACON (",)),
        "Beacon block residue (BEACON (...) -- refusal shared with "
        "server._promote_mapped_metadata_reason / _classify_node_map_state",
    ),
    ManagedMetadataKind(
        "program_interface", "skip_trail", "note", _detect_program_interface,
        "opencode-companion registry_from_note / extract_yaml_block",
    ),
    ManagedMetadataKind(
        "stage_configuration", "skip_trail", "note", _detect_stage_configuration,
        "opencode-companion oc_preflight standing_*_from_note / seats_from_note / cast_from_note",
    ),
    ManagedMetadataKind(
        "conductor_state", "skip_trail", "note", _detect_conductor_state,
        "opencode-companion oc_view.summarize_state",
    ),
    ManagedMetadataKind(
        "dispatch_block", "skip_trail", "note", _detect_dispatch_block,
        "dispatch YAML in dispatched-worker sockets (no script parser; read by agents)",
    ),
    ManagedMetadataKind(
        "estate_payload", "skip_trail", "note", _detect_estate_payload,
        "daemon glimpse_estate_payload.extract_estate_json_candidates / parse_estate_payload",
    ),
    ManagedMetadataKind(
        "seat_manifest", "skip_trail", "note", _detect_seat_manifest,
        "opencode-companion oc_pack.parse_manifest (map / skyview lines)",
    ),
    ManagedMetadataKind(
        "snapshot_node", "skip_trail", "name", _detect_snapshot_node,
        "opencode-companion oc_sessions SNAPSHOT_PREFIX / SHELF_SNAPSHOT_PREFIX",
    ),
    ManagedMetadataKind(
        "ledger", "skip_trail", "name", _detect_ledger,
        "the program Ledger node's #prog-ledger name tag",
    ),
    ManagedMetadataKind(
        "cartographer_mapped_node", "structural", "structural", None,
        "server._classify_node_map_state -- the ancestor walk refuses the node outright",
    ),
)


# ---------------------------------------------------------------------------
# The three queries.
# ---------------------------------------------------------------------------


# @beacon[
#   id=mcp-api@managed-metadata-detect,
#   role=ƒ detect_managed_metadata(note, name),
#   slice_labels=nexus--anchors,nexus--mcp-api,
#   kind=ast,
#   comment=THE ONE managed-metadata inventory ([ap:BNNUZ4]): every metadata block the system writes into Workflowy notes or names, one detector per kind, so mutation verbs never prepend prose to their own machine-readable blocks. Three queries over one deterministic registry: detect_managed_metadata (first kind of any guard), detect_trail_skip_metadata (skip_trail kinds only -- anchor.point.promote's question: still move/copy, but NO '↩ moved from'/'↩ derived from' trail line; the ledger row's info field names the kind), and first_refuse_guard_hit (the orphaned Cartographer first-line prefixes behind server._promote_mapped_metadata_reason, byte-identical to the retired _PROMOTE_MAPPED_METADATA_RE). Skip-trail kinds (owners documented per kind): program_interface YAML, StageConfiguration standing_*/seats/cast fences, ConductorState fences, dispatch: socket blocks, estate payloads (via the daemon's own candidate extractor), seat-base manifest map/skyview lines, 📸 Snapshot·/📸 Shelf Snapshot· names, #prog-ledger names. Mapped FILE/FOLDER/AST nodes stay a STRUCTURAL refusal (_classify_node_map_state), never a content skip. Recognition-only detectors biased toward recall: a false managed verdict only skips a trail line; a miss corrupts a managed note. Pure; no I/O.,
# ]
def detect_managed_metadata(
    note: Optional[str] = None, *, name: Optional[str] = None
) -> Optional[str]:
    """The first matching managed kind of ANY guard, or None.

    ``note``/``name`` are SEMANTIC text (wire-decoded by the caller). Registry
    order is the answer order: deterministic, refuse kinds first.
    """
    for kind in _KINDS:
        if kind.detect is not None and kind.detect(note or "", name):
            return kind.kind
    return None


def detect_trail_skip_metadata(
    note: Optional[str] = None, *, name: Optional[str] = None
) -> Optional[str]:
    """The first matching SKIP-TRAIL kind, or None -- point.promote's question.

    Refuse-mapped kinds are deliberately excluded: by the time a caller asks
    this, its mapped-node refusal has already run (an AST_QUALNAME:/MD_PATH:/
    ``BEACON (`` first line is refused, never trail-skipped).
    """
    for kind in _KINDS:
        if kind.guard == "skip_trail" and kind.detect is not None and kind.detect(note or "", name):
            return kind.kind
    return None


def first_refuse_guard_hit(first_line: str) -> Optional[str]:
    """The matched refuse-mapped first-line prefix, or None.

    Byte-identical to the retired server regex: returns the matched prefix
    (``AST_QUALNAME:`` / ``MD_PATH:`` / ``BEACON (``) so refusal detail text
    is unchanged. Callers pass the note's FIRST semantic line.
    """
    match = _REFUSE_FIRST_LINE_RE.match(first_line or "")
    return match.group(1) if match else None
