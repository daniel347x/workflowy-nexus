"""Pure estate simple-form interpretation. No acquisition or rendering here."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

SIMPLE_FORM_ERROR_CODES = (
    "simple_form_double_match", "simple_form_descend_refused",
    "simple_form_nesting_refused", "simple_form_unresolved",
    "simple_form_wrong_surface",
)
# Handle-shaped bare strings (CF-06): [ap:CORE] AP-IDs, or a UUID-hex run of
# >= 8 chars (hex at both ends), optionally dashed and optionally bracketed —
# exactly the shapes the ONE shared resolver accepts downstream
# (resolve_uuid_or_anchor_point_handle: prefix kernel floor 8 + the
# unwrap_bracketed_uuid_handle bracket grammar). A 9-35-char prefix, a dashed
# partial or a 32-hex undashed UUID used to fall through to named_group and
# fail as an unknown group. A group whose name looks like hex is arbitrated
# by resolve_bare_string_decision (the double-match rule), never guessed.
_HANDLE = re.compile(
    r"(?:\[ap:[A-Za-z0-9]+\]"
    r"|\[[0-9a-fA-F]{8}(?:[0-9a-fA-F-]*[0-9a-fA-F])?\]"
    r"|[0-9a-fA-F]{8}(?:[0-9a-fA-F-]*[0-9a-fA-F])?"
    r")\Z",
    re.I,
)
_FORMS = {"group", "dock", "tags", "symbols"}
_BLOB_KEYS = {"kind", "group_id", "root_uuid", "lightning", "selection"}


@dataclass(frozen=True)
class SimpleFormResult:
    ok: bool
    form: str
    text: str = ""
    alias: str = ""
    spec: dict | None = None
    lens: dict | None = None
    # Resolution operands, not a second grammar. Caller replaces these via
    # its ordinary UUID grace/resolver before using the lowered request.
    root: str | None = None
    requires_dock: bool = False
    raw: Any = None
    error_code: str = ""
    error_message: str = ""
    is_simple: bool = False


@dataclass(frozen=True)
class BareStringDecision:
    role: str
    hit: Any = None
    error_code: str = ""
    error_message: str = ""


@dataclass(frozen=True)
class NodeRoleDecision:
    role: str
    error_code: str = ""
    error_message: str = ""


def _error(message: str, code: str = "simple_form_unresolved") -> SimpleFormResult:
    return SimpleFormResult(False, "error", error_code=code,
                            error_message=f"{message}; see describe for the accepted simple forms or full render_spec.")


# @beacon[
#   id=simple-form@normalize,
#   slice_labels=nexus--mcp-api,
#   kind=ast,
#   comment=ONE pure simple-form grammar for estate notes/calls, glimpse render_spec and render-only lens ingress. Lowers to existing requests; no cache, transport, Dock classification or rendering.,
# ]
def normalize_simple_form(raw: Any, *, surface: str) -> SimpleFormResult:
    """Interpret one entry, retaining formal requests verbatim and owning copies."""
    if surface not in {"estate_note", "estate_call", "glimpse_run", "slice_group"}:
        raise ValueError(f"unknown simple-form surface: {surface}")
    # Notes already supply JSON-decoded values. Other ingress surfaces also
    # accept JSON strings; never mistake malformed JSON for a group name.
    if isinstance(raw, str) and surface != "estate_note":
        encoded = raw.strip()
        if "{" in encoded and not encoded.startswith(('{', '[', '"')):
            return _error("unquoted text with a JSON brace is not a group-name simple form")
        if encoded and encoded[0] in '{["' and not _HANDLE.fullmatch(encoded):
            try:
                raw = json.loads(encoded)
            except ValueError as exc:
                return _error(f"invalid JSON: {exc}")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return _error("empty string: expected a group name, Dock or estate handle")
        if _HANDLE.fullmatch(text):
            return SimpleFormResult(True, "bare_handle", text=text, alias=text, raw=text)
        return SimpleFormResult(True, "named_group", text=text, raw=raw,
                                lens={"kind": "group", "group_handle": text, "match_scope": "name"})
    if isinstance(raw, list):
        return SimpleFormResult(True, "formal_array", raw=deepcopy(raw))
    if not isinstance(raw, dict):
        return _error(f"entry is {type(raw).__name__}; expected a group name, simple-form object or render_spec")
    data = deepcopy(raw)
    kind = str(data.get("kind") or "").strip().lower()
    # A formal LensSpec has its own closed-key parser. Its 'tags' key and
    # subtree 'descend' are NOT shorthand keys. Keep that grammar separate.
    if surface == "slice_group" and "kind" in data and not {"dock", "symbols", "group"}.intersection(data):
        return SimpleFormResult(True, "formal_spec", lens=data, raw=data)
    def invalid(message, code="simple_form_unresolved"):
        from dataclasses import replace
        return replace(_error(message, code), is_simple=bool(_FORMS.intersection(data)))

    if "descend" in data and "dock" not in data:
        return invalid("descend is legal only on the Dock form, not a group/tags/symbols or formal spec", "simple_form_descend_refused")
    form_keys = _FORMS.intersection(data)
    if form_keys and _BLOB_KEYS.intersection(data):
        return invalid("both simple-form and render_spec keys supplied; choose one form or a full spec")
    # Preserve the established spec-first Saved-Tabs wrapper contract.
    if isinstance(data.get("spec"), dict):
        return SimpleFormResult(True, "formal_spec", spec=data["spec"], raw=data)
    if kind in {"glimpse-slice-groups-export", "glimpse_anchor_views_export"} or isinstance(data.get("expand_groups"), list) or isinstance(data.get("anchor_views"), list):
        return SimpleFormResult(True, "formal_spec", raw=data)
    if len(form_keys) > 1:
        return invalid("multiple simple-form keys supplied; choose group, dock, tags or symbols")
    if not form_keys:
        if kind in {"raw_root", "slice", "slice_override", "lightning_rod"} or any(data.get(k) is not None for k in _BLOB_KEYS - {"kind"}):
            return SimpleFormResult(True, "formal_spec", spec=data, raw=data)
        return _error('no "spec" object or simple form; expected a JSON array, group name or render_spec blob')
    form = next(iter(form_keys))
    allowed = {"group", "alias", "title", "url"} if form == "group" else {form, "alias", "descend" if form == "dock" else "root"}
    if set(data) - allowed:
        return invalid(f"unknown keys on {form} form: {sorted(map(str, set(data) - allowed))}")
    value = data[form]
    if form == "group":
        if not isinstance(value, str) or not value.strip():
            return invalid("group must be a non-empty name or group id")
        return SimpleFormResult(True, "passthrough_group", text=value.strip(), raw=data,
                                lens={"kind": "group", "group_handle": value.strip(), "match_scope": "name"})
    if form == "dock":
        if not isinstance(value, str) or not value.strip():
            return invalid("dock must be a non-empty node handle")
        if "descend" in data and not isinstance(data["descend"], bool):
            return invalid("Dock descend must be a JSON boolean (true or false)")
        root = text = value.strip()
        policy = "all" if data.get("descend", False) else "stop_at_child_anchors"
        spec = {"root_uuid": root, "descend_policy": policy}
        # The public token is canonical; parse_lens_spec owns conversion to
        # the historical engine token. No engine comparison changes.
        lens = {"kind": "subtree", "root_handle": root, "descend": policy}
    else:
        if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
            return invalid(f"{form} must be a non-empty list of strings")
        root = data.get("root")
        if not isinstance(root, str) or not root.strip():
            return invalid(f"{form} requires a non-empty root handle")
        root = root.strip()
        value = [v.strip() for v in value]
        text = ",".join(value)
        if form == "tags":
            spec = {"root_uuid": root, "match_scope": "name", "lightning": {"mode": "render_tags", "tags": value, "postfix_policy": "slice", "match_scope": "name"}}
            lens = {"kind": "tags", "root_handle": root, "tags": value, "match_scope": "name"}
        else:
            if surface == "slice_group":
                return invalid("symbols are not a LensSpec atom; use lightning_rod.render_symbols", "simple_form_wrong_surface")
            spec = {"lightning": {"mode": "render_symbols", "symbols": value, "root_uuids": [root]}}
            lens = None
    alias = data["alias"] if isinstance(data.get("alias"), str) else text
    return SimpleFormResult(True, form, text=text, alias=alias, spec=spec, lens=lens,
                            root=root, requires_dock=form == "dock", raw=data)


# @beacon[
#   id=simple-form@bare-decision,
#   slice_labels=nexus--mcp-api,
#   kind=ast,
#   comment=Pure node/group hit decision over caller-acquired candidates; refuses any ambiguous hit or cross-domain collision instead of guessing.,
# ]
def resolve_bare_string_decision(text, *, node_hits, group_hits) -> BareStringDecision:
    """Choose a unique identity only after BOTH resolver results are known."""
    if len(node_hits) > 1 or len(group_hits) > 1 or (node_hits and group_hits):
        return BareStringDecision("error", error_code="simple_form_double_match", error_message=f"{text!r} matches nodes {node_hits!r} and groups {group_hits!r}; choose an explicit group or Dock form; see describe")
    if node_hits:
        return BareStringDecision("node", node_hits[0])
    if group_hits:
        return BareStringDecision("group", group_hits[0])
    return BareStringDecision("error", error_code="simple_form_unresolved", error_message=f"{text!r} did not resolve to a node or slice group; check the handle or system.cache.refresh; see describe")


# @beacon[
#   id=simple-form@node-role,
#   slice_labels=nexus--mcp-api,
#   kind=ast,
#   comment=Pure Dock-first node-role decision; a non-Dock inside an estate note is never another estate. Acquisition and note parsing remain with the originator.,
# ]
def decide_node_role(*, is_anchor, note_parses_as_estate, inside_note) -> NodeRoleDecision:
    """Dock identity wins even when its description happens to parse."""
    if is_anchor:
        return NodeRoleDecision("dock")
    if inside_note:
        return NodeRoleDecision("error", "simple_form_nesting_refused", "estates do not nest: a bare handle inside a note must be an Anchor Dock, not an estate/plain node; see describe")
    if note_parses_as_estate is None:
        return NodeRoleDecision("read_note")
    if note_parses_as_estate:
        return NodeRoleDecision("estate")
    return NodeRoleDecision("error", "simple_form_unresolved", "node is neither an Anchor Dock nor an estate (note did not parse); use node.read for an ordinary note; see describe")
