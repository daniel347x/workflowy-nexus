"""The archive store (Archive Reads U1, §4.1–§4.2).

ONE in-process ``ArchiveStore`` lists the archive folder, parses every file
through the ONE format authority (:mod:`workflowy_mcp.node_archive` — no
other module reads archive bytes), classifies each file against one live
cache view, builds the overlay of visible records, and answers the two
lookup questions the rest of the feature asks: *would an archive answer
this handle?* (the fallback gate) and *which AP-IDs do the archives carry?*
(AP-ID allocation).

Startup loads the corpus in a joined data worker; ordinary discovery stays
lazy and change-driven (Axiom 17): ``ensure_loaded`` lists the folder and
stats each entry on every call, parses a file only when its
 ``(mtime_ns, size)`` changed or it is new, and drops vanished files.  No
TTL or reload timer. Its one derived SQLite catalog, beside
``archive_folder.json`` in the runtime folder, keeps reduced unit facts and
append-only AP-core memory. Only a missing or damaged catalog builds in a
background data worker. The resident corpus keeps every record and edge but
elides notes larger than 1 MiB after verification. Original bodies are read
temporarily for content consumers, never installed back in the store. Only
the mount verb makes the sanctioned ``mount_parent_id`` archive edit; it
serializes a complete verified original, never the resident representation.
The catalog never writes archive files or stores notes.
"""

from __future__ import annotations

import json
import hashlib
import logging
import os
import threading
import time
from collections import ChainMap
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Callable, Mapping

from .carto_job_governance import atomic_write_text
from .node_archive import (
    ArchiveError,
    archive_mount_parent,
    archive_scope,
    parse_archive,
    serialize_archive,
    with_mount_parent,
)

# The store holds only these states, exactly one per file (§1.4 / §4.1.3).
FILE_STATE_UNREADABLE = "unreadable"
FILE_STATE_SKIPPED = "skipped"
FILE_STATE_DORMANT = "dormant"
FILE_STATE_SUPERSEDED = "superseded"
FILE_STATE_ORPHANED = "orphaned"
FILE_STATE_ACTIVE = "active"

# This is a resident representation threshold, not a read or write ceiling.
ARCHIVE_NOTE_ELISION_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ArchiveFileEntry:
    """One inventory row: one file in the folder with exactly one state.

    ``root_ap_id`` is the AP core carried by the root record's ORIGINAL
    name ("" when the records are unavailable — a vault export dropped
    them, or the file is unreadable); ``planted_under_name`` is the planted
    parent's display name (a live node's, or an archived record's original
    name) or None when the archive plants at the top level / is not
    planted.
    """

    name: str
    path: str
    state: str
    reason: str
    archive_name: str = ""
    exported_at: str = ""
    scope: str = ""
    root_ids: "tuple[str, ...]" = ()
    node_count: int = 0
    visible_count: int = 0
    planted_parent_id: "str | None" = None
    source_parent_id: "str | None" = None
    mount_parent_id: "str | None" = None
    root_ap_id: str = ""
    planted_under_name: "str | None" = None


@dataclass(frozen=True)
class ArchiveFacts(Mapping):
    """Id/scalar footprint for one exact view and archive-store generation.

    The generation's parsed corpus is shared with the store (never a live
    view or its records); decorated records stay in the overlay. Persistent
    maps let unrelated writes share the footprint and
    let marker/ancestor changes replace only their own cells.
    """

    generation: tuple
    corpus: Any
    files: tuple
    per_file_ids: Any
    per_file_membership: Any
    visible_ids: Any
    normalized_ids: Any
    ap_index: Any
    marked_ids: Any
    marked_directory: Any
    archive_ids: frozenset
    record_components: Any
    parent_ids: frozenset
    archive_parents: Any
    root_planting: Any
    planted_chains: Any
    chain_files: Any
    sibling_max: Any

    def __iter__(self):
        return iter(self.__dataclass_fields__)

    def __len__(self):
        return len(self.__dataclass_fields__)

    def __getitem__(self, key):
        if key not in self.__dataclass_fields__:
            raise KeyError(key)
        return getattr(self, key)

    def provenance_for(self, record_id):
        path = self.visible_ids.get(record_id)
        if path is None:
            return None
        entry = next(entry for entry in self.files if entry.path == path)
        return {
            "archive_file": path,
            "archive_name": entry.archive_name,
            "exported_at": entry.exported_at,
            "archive_root": entry.root_ids[0] if entry.root_ids else "",
            "state": entry.state,
        }


class ArchiveOverlay:
    """The overlay for one live generation (§4.2.3) — frozen; lazily built view.

    ``records`` are the slim 📦-marked overlay records (one per visible
    archived record, never the parsed originals). ``elided_ids`` is a small
    scalar directory; complete bodies belong only to request-owned views.
    ``augmented_view`` is constructed
    DIRECTLY — never through the deep-copying ``build`` classmethod — the
    first time it is asked for, and cached once per overlay.
    """

    __slots__ = (
        "live_view",
        "records",
        "by_id",
        "visible_ids",
        "ap_index",
        "provenance",
        "files",
        "store_generation",
        "planted_chains",
        "elided_ids",
        "_augmented_holder",
    )

    def __init__(
        self,
        *,
        live_view: Any,
        records: "tuple[dict[str, Any], ...]",
        by_id: Mapping[str, dict[str, Any]],
        visible_ids: frozenset,
        ap_index: Mapping[str, "list[str]"],
        provenance: Mapping[str, dict[str, Any]],
        files: "tuple[ArchiveFileEntry, ...]",
        store_generation: int,
        planted_chains: "Mapping[str, frozenset] | None" = None,
        elided_ids: "tuple[str, ...]" = (),
    ) -> None:
        object.__setattr__(self, "live_view", live_view)
        object.__setattr__(self, "records", records)
        object.__setattr__(self, "by_id", by_id)
        object.__setattr__(self, "visible_ids", visible_ids)
        object.__setattr__(self, "ap_index", ap_index)
        object.__setattr__(self, "provenance", provenance)
        object.__setattr__(self, "files", files)
        object.__setattr__(self, "store_generation", store_generation)
        object.__setattr__(
            self, "planted_chains", planted_chains if planted_chains is not None else {}
        )
        object.__setattr__(self, "_augmented_holder", [])
        object.__setattr__(self, "elided_ids", elided_ids)

    @property
    def augmented_view(self) -> Any:
        """Compose once, sharing live records and carrying their indexed base."""
        holder = self._augmented_holder
        if holder:
            return holder[0]
        from .coherence.cache_view import CacheView
        from .cache_index import note_derived_view

        live = self.live_view
        view = CacheView(
            epoch_number=live.epoch_number,
            epoch_id=live.epoch_id,
            adopted_sequence=live.adopted_sequence,
            nodes_export={
                **live.nodes_export,
                "nodes": [*live.nodes_export["nodes"], *self.records],
            },
            nodes_by_id={**live.nodes_by_id, **dict(self.by_id)},
            account_scope_id=live.account_scope_id,
        )
        note_derived_view(view, base=live, augmented=True)
        holder.append(view)
        return view


# @beacon[
#   id=nexus-archives@decorate-record,
#   role=archive record decoration kernel,
#   slice_labels=nexus--archives,
#   kind=ast,
#   comment=The one decoration kernel for a parsed archive record and its file-state plus root parent/priority key. Copies in original key order and marks the raw name once; returns held provenance and AP metadata for pointer-only recomposition. Test records freeze here once so augmented views preserve their identity; production records remain plain dicts.,
# ]
def _decorate_archive_record(record, entry, priority):
    """Decorate once, never mutate afterwards; fresh and reuse share this kernel."""
    from .archive_context import ARCHIVE_RECORD_KEY
    from .client.api_client_nexus import _insert_leading_name_emojis, _split_leading_ap_handle
    from .coherence.cache_view import _deep_freeze, is_test_deep_freeze_active

    provenance = {
        "archive_file": entry.path,
        "archive_name": entry.archive_name,
        "exported_at": entry.exported_at,
        "archive_root": entry.root_ids[0] if entry.root_ids else "",
        "state": entry.state,
    }
    overlay_record = dict(record)
    overlay_record["name"] = _archive_marked_name(
        record.get("name"), _split_leading_ap_handle, _insert_leading_name_emojis,
    )
    if str(record.get("id")) in entry.root_ids:
        overlay_record["parent_id"] = entry.planted_parent_id
        if "parentId" in overlay_record:
            overlay_record["parentId"] = entry.planted_parent_id
        overlay_record["priority"] = priority
    overlay_record[ARCHIVE_RECORD_KEY] = dict(provenance)
    if is_test_deep_freeze_active():
        overlay_record = _deep_freeze(overlay_record, {})
    return overlay_record, provenance, _record_ap_core(record.get("name"))


# ---------------------------------------------------------------------------
# The remembered archive folder (§4.10 — the daemon's memory; Axiom 15)
# ---------------------------------------------------------------------------

# Reentrant: remember_archive_folder_from_reply holds it while calling
# read_remembered_archive_folder() for the once-per-process cold load.
_REMEMBERED_FOLDER_LOCK = threading.RLock()
_REMEMBERED_FOLDER_LOADED = False
_REMEMBERED_FOLDER_VALUE = ""
_REMEMBERED_FOLDER_LEARNED_AT: "str | None" = None
_REMEMBERED_FOLDER_DIRTY = False


def _archive_folder_memory_path():
    from .config import get_runtime_base_dir

    return get_runtime_base_dir() / "archive_folder.json"


def read_remembered_archive_folder() -> str:
    """The remembered archive folder: the daemon's memory of the last value
    the extension reported (Axiom 15).

    Read from ``archive_folder.json`` in the runtime base dir ONCE per
    process; afterwards the in-memory value is returned without re-reading.
    A missing, malformed or unreadable file yields "" (no folder configured:
    the store performs no file I/O and every lookup misses).  Never raises.

    (The daemon's own memory file is parsed with the JSONDecoder API rather
    than the loads helper: §U1.3's negative postcondition keeps this module
    free of any direct JSON decoding call, so no archive byte is ever read
    outside the format authority.  This file is daemon config, not an
    archive — the different spelling is transparency, not a second reader.)
    """
    global _REMEMBERED_FOLDER_LOADED, _REMEMBERED_FOLDER_VALUE
    global _REMEMBERED_FOLDER_LEARNED_AT
    with _REMEMBERED_FOLDER_LOCK:
        if not _REMEMBERED_FOLDER_LOADED:
            value = ""
            learned_at: "str | None" = None
            try:
                text = _archive_folder_memory_path().read_text(encoding="utf-8")
                data = json.JSONDecoder().decode(text)
                if isinstance(data, dict):
                    raw = data.get("archive_folder")
                    if isinstance(raw, str):
                        value = raw.strip()
                    raw_learned = data.get("learned_at")
                    if isinstance(raw_learned, str) and raw_learned:
                        learned_at = raw_learned
            except Exception:  # noqa: BLE001 - a missing/unreadable memory is "" (state A)
                value = ""
                learned_at = None
            _REMEMBERED_FOLDER_VALUE = value
            _REMEMBERED_FOLDER_LEARNED_AT = learned_at
            _REMEMBERED_FOLDER_LOADED = True
        return _REMEMBERED_FOLDER_VALUE


def remembered_archive_folder_learned_at() -> "str | None":
    """When the remembered folder value was learned (the memory file's
    ``learned_at``), or None when never learned.  Never raises."""

    read_remembered_archive_folder()
    with _REMEMBERED_FOLDER_LOCK:
        return _REMEMBERED_FOLDER_LEARNED_AT


# @beacon[
#   id=nexus-archives@remember-archive-folder,
#   role=remember_archive_folder_from_reply(reply),
#   slice_labels=nexus--archives,nexus--config,
#   kind=ast,
#   comment=§4.10 (Axiom 15): the daemon's memory of the extension's archive_folder option, called from _resolve_note_session_config right after every settings reply. A reply without the key (an older extension) changes nothing; a changed trimmed value updates the in-memory value AT ONCE and rewrites archive_folder.json in the runtime dir atomically ({"archive_folder", "learned_at"}) — UNLESS the current operation is augmented, in which case the file write DEFERS to the next non-augmented settings read (the dirty flag flushes even on an unchanged value; Axiom 5, E36). Every archive read uses the remembered value; no archive read ever performs a settings round trip.,
# ]
def remember_archive_folder_from_reply(reply: Any) -> None:
    """Learn the extension's ``archive_folder`` from one settings reply (§4.10).

    Called from ``_resolve_note_session_config`` right after the reply
    arrives.  A reply WITHOUT the key (an older extension) changes nothing.
    Otherwise the in-memory value updates AT ONCE when it differs, and the
    memory file is rewritten atomically with a fresh ``learned_at`` —
    UNLESS the current operation is augmented (an overlay is installed):
    then the FILE WRITE waits for the next settings read outside an
    augmented operation (Axiom 5; E36) — the in-memory value is already the
    truth for this process, and the deferred write flushes at the next
    non-augmented call even when the reported value is unchanged.  Never
    raises.
    """
    global _REMEMBERED_FOLDER_LOADED, _REMEMBERED_FOLDER_VALUE
    global _REMEMBERED_FOLDER_LEARNED_AT, _REMEMBERED_FOLDER_DIRTY

    if not isinstance(reply, dict) or "archive_folder" not in reply:
        return
    raw = reply.get("archive_folder")
    value = raw.strip() if isinstance(raw, str) else ""
    from .archive_context import current_archive_context

    context = current_archive_context()
    augmented = context is not None and context.overlay is not None
    learned_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _REMEMBERED_FOLDER_LOCK:
        if not _REMEMBERED_FOLDER_LOADED:
            read_remembered_archive_folder()
        if value == _REMEMBERED_FOLDER_VALUE:
            # A deferred write still flushes here: the reported value being
            # unchanged does not mean the FILE has it yet (E36).
            if _REMEMBERED_FOLDER_DIRTY and not augmented:
                _write_archive_folder_memory(value, _REMEMBERED_FOLDER_LEARNED_AT)
                _REMEMBERED_FOLDER_DIRTY = False
            return
        _REMEMBERED_FOLDER_VALUE = value
        _REMEMBERED_FOLDER_LEARNED_AT = learned_at
        _REMEMBERED_FOLDER_LOADED = True
        if augmented:
            _REMEMBERED_FOLDER_DIRTY = True
            return
    _write_archive_folder_memory(value, learned_at)


def _write_archive_folder_memory(value: str, learned_at: "str | None") -> None:
    """Atomically write ``archive_folder.json`` (§4.10).  Never raises."""

    try:
        payload = {"archive_folder": value, "learned_at": learned_at}
        atomic_write_text(
            _archive_folder_memory_path(),
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )
    except Exception:  # noqa: BLE001 - a failed memory write is never loud
        return


def _reset_archive_folder_memory_for_tests() -> None:
    """Test seam: clear the process memory so the next read re-loads the
    file (the memory is once-per-process in production)."""

    global _REMEMBERED_FOLDER_LOADED, _REMEMBERED_FOLDER_VALUE
    global _REMEMBERED_FOLDER_LEARNED_AT, _REMEMBERED_FOLDER_DIRTY
    with _REMEMBERED_FOLDER_LOCK:
        _REMEMBERED_FOLDER_VALUE = ""
        _REMEMBERED_FOLDER_LEARNED_AT = None
        _REMEMBERED_FOLDER_LOADED = False
        _REMEMBERED_FOLDER_DIRTY = False


def _record_ap_core(name: Any) -> "str | None":
    """The uppercase AP core at a record name's leading edge, or None.

    The ONE AP grammar: ``_AP_ID_LEADING_RE`` after
    ``_lstrip_leading_ws_and_emoji``, exactly as
    ``resolve_uuid_from_anchor_point`` scans (§4.1.4).
    """
    if not isinstance(name, str) or not name:
        return None
    from .client.api_client_nexus import _AP_ID_LEADING_RE, _lstrip_leading_ws_and_emoji

    match = _AP_ID_LEADING_RE.match(_lstrip_leading_ws_and_emoji(name))
    if not match:
        return None
    return match.group(1).upper()


def _archive_nest(flat_nodes: "list[dict[str, Any]]") -> "list[dict[str, Any]]":
    """The exporter's own nest callable (§4.1.1, premise P14).

    ``_write_node_export_archive`` passes ``client._build_hierarchy``; the
    builder never touches ``self``, so ONE bare-instance binding is
    byte-equivalent for the store's parses.
    """
    from .client.api_client_etch import WorkFlowyClientEtch

    global _ARCHIVE_NEST_ETCH
    if _ARCHIVE_NEST_ETCH is None:
        _ARCHIVE_NEST_ETCH = object.__new__(WorkFlowyClientEtch)
    return _ARCHIVE_NEST_ETCH._build_hierarchy(list(flat_nodes))


_ARCHIVE_NEST_ETCH: Any = None


# @beacon[
#   id=nexus-archives@elide-resident-notes,
#   role=resident archive body reduction,
#   slice_labels=nexus--archives,ra-workflowy-cache,
#   kind=ast,
#   comment=Drops oversized note strings only after original format verification and catalog reduction. Keeps every record title and edge plus original byte lengths and a pinned whole-file hash; supported note aliases cannot retain a second body.,
# ]
def _elide_archive_notes(document, file_sha256):
    """Reduce an owned verified document in memory, never archive bytes."""
    from .archive_context import ARCHIVE_ELISION_KEY
    from .archive_texts import archive_elision_stub

    for record in document["nodes"]:
        fields = {
            key: value for key in ("note", "no")
            if isinstance((value := record.get(key)), str)
        }
        if not any(len(value.encode("utf-8")) > ARCHIVE_NOTE_ELISION_BYTES
                   for value in fields.values()):
            continue
        original = str(record.get("note") or record.get("no") or "")
        size = len(original.encode("utf-8"))
        facts = {"note_bytes": size, "file_sha256": file_sha256}
        stub = archive_elision_stub(size)
        for key in fields:
            record[key] = stub
        record[ARCHIVE_ELISION_KEY] = facts


def _unreadable_parsed(path: str, name: str, mtime_ns: int, size: int, reason: str, sha256=None) -> dict:
    return {
        "_catalog_fact": {"path": path, "name": name, "size": size, "mtime_ns": mtime_ns,
                          "sha256": sha256, "state": "unreadable", "reason": reason},
        "path": path,
        "name": name,
        "mtime_ns": mtime_ns,
        "size": size,
        "state": FILE_STATE_UNREADABLE,
        "reason": reason,
        "document": None,
        "scope": "",
        "mount_parent_id": None,
        "source_parent_id": None,
        "root_ids": (),
        "archive_name": "",
        "exported_at": "",
        "node_count": 0,
        "cores": {},
        "visible_ids": (),
        "visible_records": (),
    }


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


# @beacon[
#   id=nexus-archives@archive-store,
#   role=📦 ArchiveStore,
#   slice_labels=nexus--archives,ra-workflowy-cache,
#   kind=ast,
#   comment=The one archive store verifies original files before reducing catalog facts and oversized resident notes. Pinned original reads and request-owned derived views restore bodies without retaining them; visibility planting AP reservations and the one slim overlay slot remain unchanged. Only mount writes archive bytes from complete originals.,
# ]
class ArchiveStore:
    """One slim verified corpus, lazy catalog, and decorated-overlay slot."""

    def __init__(
        self,
        *,
        folder_provider: "Callable[[], str] | None" = None,
        catalog_path: "str | os.PathLike | None" = None,
    ) -> None:
        self._folder_provider = folder_provider or read_remembered_archive_folder
        self._catalog_path = catalog_path
        self._catalog = None
        self._mutex = threading.Lock()
        # Parsed documents keyed by absolute path as listed.
        self._parsed: "dict[str, dict[str, Any]]" = {}
        self._store_generation = 0
        self._generation_identity = object()
        self._last_listing_signature: "tuple | None" = None
        self._folder_reason: "str | None" = None  # unreadable-folder reason
        self._folder_value: str = ""  # the last configured folder value (§5.4 texts)
        self._all_cores: "Mapping[str, str]" = MappingProxyType({})
        # The ONE holder: (last composed live view, generation, overlay|None,
        # per-file decoration state). Every composition replaces it, even
        # when zero records need re-decoration; no predecessor is retained.
        self._overlay_slot: "tuple[Any, int, ArchiveOverlay | None, dict] | None" = None

    @property
    def catalog(self):
        """The ONE lazy catalog; tests can inject its path independently."""
        with self._mutex:
            if self._catalog is None:
                from .archive_catalog import ArchiveCatalog

                self._catalog = ArchiveCatalog(self, self._catalog_path)
            return self._catalog

    # @beacon[
    #   id=archive-store@sync-catalog,
    #   role=ArchiveStore.sync_catalog: startup catalog-only pass,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Opens the one lazy catalog and feeds its startup pass through the existing folder lister without loading resident records; startup schedules a missing/damaged build only after its old corpus load finishes.,
    # ]
    def sync_catalog(self):
        """Startup's catalog-only pass, before the unchanged resident load.

        Uses the same lister as ensure_loaded, without loading the corpus.
        A new catalog publishes memory first; its build is scheduled by the
        startup owner after load_archive_facts has finished.
        """
        catalog = self.catalog
        catalog.open()
        folder = str(self._folder_provider() or "").strip()
        listed = self._list_folder(folder) if folder else {}
        catalog.sync({} if isinstance(listed, str) else listed, folder=folder,
                     reason=listed if isinstance(listed, str) else None)
        return catalog

    # -- loading -----------------------------------------------------------

    @property
    def folder_unreadable_reason(self) -> "str | None":
        """Why the folder itself could not be read, when it could not (§5.4
        state C); None when the folder is usable or absent."""
        return self._folder_reason

    def ensure_loaded(self) -> None:
        """List the folder, parse what changed, drop what vanished (§4.1.1).

        With no folder configured: no file I/O at all, no files, every
        lookup misses (state A).  A folder that cannot be resolved, listed
        or read makes the folder ``unreadable`` with the reason. Discovery,
        parsing and core composition are outside the mutex; only a complete
        generation is installed under it. Duplicate concurrent parses are
        benign: the first installation wins. The very same listing and only
        parses performed in this call feed the derived catalog; cached resident
        documents never substitute for E6/startup re-verification.
        """
        with self._mutex:
            generation = self._store_generation
            previous = self._parsed
            previous_signature = self._last_listing_signature
        try:
            folder_value = str(self._folder_provider() or "").strip()
        except Exception:  # noqa: BLE001 - a failing provider is "no folder"
            folder_value = ""
        listed = self._list_folder(folder_value) if folder_value else {}
        reason = listed if isinstance(listed, str) else None
        parsed: "dict[str, dict[str, Any]]" = {}
        catalog_facts = {}
        signature = None
        if folder_value and reason is None:
            signature = tuple(sorted(listed.keys()))
            changed = signature != previous_signature
            for path, (name, mtime_ns, size) in listed.items():
                cached = previous.get(path)
                if (
                    cached is not None
                    and cached["mtime_ns"] == mtime_ns
                    and cached["size"] == size
                ):
                    parsed[path] = cached
                    continue
                changed = True
                item = self._parse_file(path, name, mtime_ns, size)
                fact = item.pop("_catalog_fact", None)
                if fact is not None:
                    catalog_facts[path] = fact
                item["records_by_id"] = {
                    str(record.get("id")): record
                    for record in (item.get("document") or {}).get("nodes", ())
                }
                children = {}
                for record in (item.get("document") or {}).get("nodes", ()):
                    parent = record.get("parent_id") or record.get("parentId")
                    children.setdefault(str(parent) if parent else "", []).append(str(record.get("id")))
                item["record_children"] = children
                from .coherence.cache_view import _deep_freeze
                parsed[path] = _deep_freeze(item, {})
        else:
            changed = bool(previous)
        cores = self._rebuild_all_cores(parsed) if changed else None
        if folder_value or self._catalog is not None:
            self.catalog.sync({} if reason else listed, folder=folder_value,
                              reused=catalog_facts, reason=reason)
        with self._mutex:
            if self._store_generation != generation:
                return
            self._folder_value = folder_value
            self._folder_reason = reason
            self._parsed = parsed
            self._last_listing_signature = signature
            if changed:
                self._all_cores = cores
                self._store_generation += 1

    def _list_folder(
        self, folder_value: str
    ) -> "dict[str, tuple[str, int, int]] | str":
        """List the folder; return {absolute path: (name, mtime_ns, size)} or
        an unreadable-folder reason string."""
        from .tool_path_resolution import ToolPathError, resolve_tool_path

        try:
            resolution = resolve_tool_path(
                folder_value,
                param="archive_folder",
                context="archive folder",
                direction="read",
            )
            folder = resolution.resolved
        except ToolPathError as exc:
            return f"archive folder could not be resolved: {exc}"
        if not os.path.exists(folder):
            return f"archive folder does not exist: {folder}"
        if not os.path.isdir(folder):
            return f"archive folder is not a directory: {folder}"
        try:
            found: "dict[str, tuple[str, int, int]]" = {}
            with os.scandir(folder) as scan:
                for entry in scan:
                    name = entry.name
                    # Non-recursive; non-hidden ``*.json`` only (case-
                    # insensitive), so the atomic writer's ``.‹name›.‹pid›.
                    # ‹hex›.tmp`` temporaries and dotfiles are never read
                    # and never make an archive ambiguous (E12).
                    if name.startswith("."):
                        continue
                    if not name.lower().endswith(".json"):
                        continue
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                    found[entry.path] = (name, stat.st_mtime_ns, stat.st_size)
            return found
        except OSError as exc:
            return f"archive folder could not be listed: {exc}"

    def _parse_file(
        self, path: str, name: str, mtime_ns: int, size: int
    ) -> "dict[str, Any]":
        """Read one file's bytes at once and parse it through the ONE format
        authority. Any refusal makes the file ``unreadable`` (§4.1.1).
        Reduce catalog facts while the raw hash and full vault payload still
        exist, then elide oversized notes before resident publication. The
        caller consumes the transient catalog reduction in this call only.
        """
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            return _unreadable_parsed(
                path, name, mtime_ns, size, f"could not be read: {exc}"
            )
        try:
            document = parse_archive(data, nest=_archive_nest)
            block = document["archive"]
            scope = archive_scope(block)
            mount_parent_id = archive_mount_parent(block)
        except Exception as exc:  # noqa: BLE001 - any refusal is the unreadable state
            reason = str(exc) if isinstance(exc, ArchiveError) else f"{type(exc).__name__}: {exc}"
            return _unreadable_parsed(path, name, mtime_ns, size, reason, hashlib.sha256(data).hexdigest())
        nodes = document["nodes"]
        source_parent_id = block.get("source_parent_id")
        if not isinstance(source_parent_id, str):
            source_parent_id = None
        cores: "dict[str, str]" = {}
        for record in nodes:
            core = _record_ap_core(record.get("name"))
            if core is not None and core not in cores:
                cores[core] = path
        parsed = {
            "path": path,
            "name": name,
            "mtime_ns": mtime_ns,
            "size": size,
            "state": None,  # classified per live generation
            "reason": "",
            "document": document,
            "scope": scope,
            "mount_parent_id": mount_parent_id,
            "source_parent_id": source_parent_id,
            "root_ids": tuple(str(r) for r in block.get("root_ids") or ()),
            "archive_name": str(block.get("name") or ""),
            "exported_at": str(block.get("exported_at") or ""),
            "node_count": len(nodes),
            "cores": cores,
            "visible_ids": (),
            "visible_records": (),
        }
        from .archive_catalog import reduce_document

        file_sha256 = hashlib.sha256(data).hexdigest()
        parsed["sha256"] = file_sha256
        parsed["_catalog_fact"] = reduce_document(
            document, path=path, name=name, mtime_ns=mtime_ns, size=len(data),
            sha256=file_sha256,
        )
        if scope == "vault":
            # Skipped files keep only their block and their cores; their
            # records are dropped from memory after classification (E23).
            parsed["document"] = {"archive": document["archive"], "nodes": []}
        else:
            _elide_archive_notes(document, file_sha256)
        return parsed

    # @beacon[
    #   id=nexus-archives@read-original-document,
    #   role=pinned original archive reader,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Reads original bytes through the existing format authority and requires the resident generation's whole-file hash. Missing damaged or replaced files fail loudly instead of mixing an old hierarchy with new content; no store or catalog publication.,
    # ]
    def _read_original_document(self, path, expected_sha256):
        """Return a complete verified original, never a resident stub document."""
        try:
            with open(path, "rb") as handle:
                data = handle.read()
            if hashlib.sha256(data).hexdigest() != expected_sha256:
                raise ArchiveError("the source file changed; retry the operation")
            return parse_archive(data, nest=_archive_nest)
        except (OSError, ArchiveError) as exc:
            raise ArchiveError(
                f"Archive original content could not be loaded from {path}: {exc}. "
                "Elided note bodies were not read or searched."
            ) from exc

    def _original_records(self, path, node_ids, expected_sha256):
        """Extract owned requested originals and release the temporary document."""
        document = self._read_original_document(path, expected_sha256)
        wanted = set(node_ids)
        records = {record["id"]: dict(record) for record in document["nodes"]
                   if record["id"] in wanted}
        if records.keys() != wanted:
            raise ArchiveError(f"Archive original records are missing from {path}; retry the operation")
        return records

    def original_note_record(self, record):
        """Restore one decorated note without loading its unrelated siblings."""
        return self.original_note_records((record,))[0]

    # @beacon[
    #   id=nexus-archives@restore-note-records,
    #   role=selected archive note restoration,
    #   slice_labels=nexus--archives,ra-workflowy-cache,
    #   kind=ast,
    #   comment=Restores only selected elided records through one pinned original read per source file. Keeps record order and untouched pointers; direct reads Scry and full-view hydration share this kernel without publishing original bodies or loading unrelated archive files.,
    # ]
    def original_note_records(self, records):
        """Return selected records with complete notes, grouped by pinned file."""
        from .archive_context import ARCHIVE_RECORD_KEY, archive_note_elision

        records = tuple(records)
        grouped = {}
        for record in records:
            facts = archive_note_elision(record)
            if facts is not None and not facts.get("loaded"):
                source = (record[ARCHIVE_RECORD_KEY]["archive_file"], facts["file_sha256"])
                grouped.setdefault(source, []).append(record)
        restored = {}
        for (path, sha256), selected in grouped.items():
            originals = self._original_records(
                path, (str(record["id"]) for record in selected), sha256,
            )
            for record in selected:
                restored[id(record)] = self._restore_note_fields(
                    record, originals[str(record["id"])],
                )
        return [restored.get(id(record), record) for record in records]

    @staticmethod
    def _restore_note_fields(record, original):
        from .archive_context import ARCHIVE_ELISION_KEY

        restored = dict(record)
        for key in ("note", "no"):
            if key in original:
                restored[key] = original[key]
            else:
                restored.pop(key, None)
        # Cache consumers use the canonical spelling; preserve the supported
        # raw alias too, without retaining either body in the resident record.
        restored["note"] = original.get("note") or original.get("no") or ""
        restored[ARCHIVE_ELISION_KEY] = {
            **record[ARCHIVE_ELISION_KEY], "loaded": True,
        }
        return restored

    # @beacon[
    #   id=nexus-archives@hydrated-read-view,
    #   role=request-owned original archive content view,
    #   slice_labels=nexus--archives,ra-workflowy-cache,mci-cache-index,
    #   kind=ast,
    #   comment=Hydrates all visible elisions or an explicitly selected subset through the pinned original reader. An empty subset shares the slim view; private full-note views retain their slim parent lineage without publishing bodies. Predicate consumers still request all originals before selection.,
    # ]
    def hydrated_view(self, overlay, node_ids=None):
        """Restore requested elisions, or all of them, without retaining bodies."""
        from .cache_index import note_derived_view
        from .coherence.cache_view import CacheView

        slim = overlay.augmented_view
        selected = None if node_ids is None else frozenset(node_ids)
        ids = overlay.elided_ids if selected is None else tuple(
            uid for uid in overlay.elided_ids if uid in selected
        )
        if not ids:
            return slim
        replacements = {
            str(record["id"]): record for record in self.original_note_records(
                [overlay.by_id[uid] for uid in ids]
            )
        }
        view = CacheView(
            epoch_number=slim.epoch_number, epoch_id=slim.epoch_id,
            adopted_sequence=slim.adopted_sequence,
            nodes_export={
                **slim.nodes_export,
                "nodes": [replacements.get(str(record["id"]), record)
                          for record in slim.nodes_export["nodes"]],
            },
            nodes_by_id={**slim.nodes_by_id, **replacements},
            account_scope_id=slim.account_scope_id,
        )
        note_derived_view(view, base=slim, augmented=False)
        return view

    def _rebuild_all_cores(self, parsed) -> "Mapping[str, str]":
        """The all-cores index (Axiom 11): every readable file's cores,
        whatever its state; ``unreadable`` contributes nothing."""
        cores: "dict[str, str]" = {}
        for item in parsed.values():
            if item["state"] == FILE_STATE_UNREADABLE:
                continue
            for core, path in item["cores"].items():
                cores.setdefault(core, path)
        return MappingProxyType(cores)

    # -- classification, shadowing, planting (§4.1.3–§4.2.2) ----------------

    def _classify(self, live_view: Any, *, live_ids=None, corpus=None,
                  previous=None, affected=None) -> "list[dict[str, Any]]":
        """One state per parsed file for THIS live view, then the overlay
        inputs: visible records, planted parents, priorities.  Deterministic
        for the same inputs (G9): everything iterates in sorted-path order.
        Live membership is borrowed, never copied. A carry replays visibility
        only for changed overlap components; disjoint files retain their ids.
        Planting is the same file-level kernel in both cases. The corpus is
        immutable after installation; classification never holds _mutex.
        """
        if live_ids is None:
            live_ids = live_view.nodes_by_id

        if corpus is None:
            with self._mutex:
                corpus = self._parsed
        parsed = [dict(item) for _, item in sorted(corpus.items())]
        old_files = {entry.path: entry for entry in previous.files} if previous is not None else {}
        for item in parsed:
            if previous is not None and item["path"] not in affected:
                old = old_files[item["path"]]
                item.update(state=old.state, reason=old.reason,
                            visible_ids=previous.per_file_ids.get(item["path"], ()),
                            visible_membership=previous.per_file_membership.get(item["path"], frozenset()),
                            visible_records=())
                if old.state in (FILE_STATE_ACTIVE, FILE_STATE_ORPHANED, FILE_STATE_SUPERSEDED):
                    item["state"] = None
                continue
            if item["state"] == FILE_STATE_UNREADABLE:
                continue
            if item["scope"] == "vault":
                item["state"] = FILE_STATE_SKIPPED
                item["reason"] = "whole-vault export; vault exports are never read"
                continue
            root_ids = item["root_ids"]
            if root_ids and root_ids[0] in live_ids:
                item["state"] = FILE_STATE_DORMANT
                item["reason"] = (
                    f"root {root_ids[0]} still lives in Workflowy (the cache "
                    "has not seen a deletion)"
                )
                continue
            item["state"] = None  # candidate; decided after shadowing

        candidates = [item for item in parsed if item["state"] is None]
        # Newest first by exported_at (the string sorts chronologically),
        # ties by file name ascending (§4.2.1): the stable two-pass sort
        # orders by name first, then re-orders by date descending.
        candidates.sort(key=lambda item: item["name"])
        candidates.sort(key=lambda item: item["exported_at"], reverse=True)

        claimed = ChainMap({}, live_ids)
        claimed_by: "dict[str, str]" = {}
        for item in candidates:
            if previous is not None and item["path"] not in affected:
                # Overlap components are disjoint by record id, so their
                # unchanged winners cannot claim any changed component's id.
                if not item["visible_ids"]:
                    item["state"] = FILE_STATE_SUPERSEDED
                continue
            visible_ids, visible_records = _visible_records_of(item, claimed)
            item["visible_ids"] = visible_ids
            item["visible_membership"] = frozenset(visible_ids)
            item["visible_records"] = visible_records
            if not visible_ids:
                item["state"] = FILE_STATE_SUPERSEDED
                shadow = claimed_by.get(item["root_ids"][0]) if item["root_ids"] else None
                item["reason"] = (
                    f"shadowed by newer archive {os.path.basename(shadow)}"
                    if shadow
                    else "no visible record (shadowed by a newer archive)"
                )
                continue
            for record_id in visible_ids:
                claimed[record_id] = True
                claimed_by.setdefault(record_id, item["path"])

        # Planting (§4.2.2): effective parent → live id / visible record of
        # another file / top level / orphan.
        by_path = {
            item["path"]: item for item in candidates if item.get("visible_ids")
        }
        edges: "dict[str, str]" = {}  # file path → the file holding its parent
        for item in by_path.values():
            target = self._resolve_parent_target(item, by_path, live_ids)
            item["planted_parent"] = target
            item["planted_parent_id"] = None
            if isinstance(target, tuple):
                edges[item["path"]] = target[0]

        # Cycles (E5): every file on a planted-parent cycle is orphaned at
        # the top level.
        for path in _find_cycle_files(edges):
            item = by_path[path]
            item["state"] = FILE_STATE_ORPHANED
            item["planted_parent"] = None
            members = [p for p in _cycle_members(edges, path) if p != path]
            names = sorted(os.path.basename(by_path[p]["path"]) for p in members)
            item["reason"] = (
                "mount cycle with " + ", ".join(names) if names else "mount cycle"
            )

        for item in by_path.values():
            if item["state"] == FILE_STATE_ORPHANED:
                continue
            target = item["planted_parent"]
            if target is None:
                # A top-level export is NOT an orphan (E25).
                item["state"] = FILE_STATE_ACTIVE
                item["reason"] = "active"
            elif isinstance(target, tuple):
                item["planted_parent_id"] = target[1]
                item["state"] = FILE_STATE_ACTIVE
                item["reason"] = "active"
            elif isinstance(target, str) and target in live_ids:
                item["planted_parent_id"] = target
                item["state"] = FILE_STATE_ACTIVE
                item["reason"] = "active"
            else:
                item["planted_parent_id"] = None
                item["planted_parent"] = None
                item["state"] = FILE_STATE_ORPHANED
                item["reason"] = (
                    f"parent {target} is in neither Workflowy nor an active archive"
                )
        return parsed

    def footprint_for(self, live_view: Any) -> ArchiveFacts:
        """Read the registered footprint, without constructing an overlay.

        Stand-alone injected stores retain the same pure composition over
        their own corpus, borrowing the view's marker partition from the
        same registered family rather than rescanning live records. Neither
        path keeps another footprint/overlay cache.
        """
        from .cache_index import index_facts

        self.ensure_loaded()
        indexed = index_facts(live_view, "archive")
        if self is get_archive_store():
            return indexed
        return _compose_archive(self, live_view, {
            "identity": index_facts(live_view, "identity"),
            ARCHIVE_TOPOLOGY: index_facts(live_view, ARCHIVE_TOPOLOGY),
        }, markers=(indexed.marked_ids, indexed.marked_directory))

    def _resolve_parent_target(
        self,
        item: "dict[str, Any]",
        by_path: "dict[str, dict[str, Any]]",
        live_ids: set,
    ) -> "str | tuple[str, str] | None":
        """The effective parent (§4.2.2): mount_parent_id, else
        source_parent_id, else None (a top-level export — not an orphan)."""
        parent = item["mount_parent_id"] or item["source_parent_id"]
        if not parent:
            return None
        if parent in live_ids:
            return parent
        for other_path in sorted(by_path):
            other = by_path[other_path]
            if other is item:
                continue
            if parent in other.get("visible_membership", other["visible_ids"]):
                return (other_path, parent)
        return parent  # exists nowhere — the caller marks the orphan

    # -- the overlay (§4.2.3) -----------------------------------------------

    # @beacon[
    #   id=nexus-archives@archive-store-overlay-for,
    #   role=ArchiveStore.overlay_for,
    #   slice_labels=nexus--archives,ra-workflowy-cache,
    #   kind=ast,
    #   comment=THE one decorated-overlay accessor: same-generation file-state and root parent/priority keys reuse held records. A non-slot live view gets its own pointer composition and replaces the ONE slot at every composition including zero re-decorations; the slot's own live view shares its overlay object. A generation change decorates afresh. Key comparison and decoration stay outside the existing read/install mutex; None still means no visible record and the two augmented spreads stay unchanged.,
    # ]
    def overlay_for(self, live_view: Any) -> "ArchiveOverlay | None":
        """The overlay for one live view, or None when nothing is visible.

        The ONE slot holds the last composition's live view, generation,
        overlay and decoration keys. Its own live view shares that overlay;
        another view composes from the held same-generation records and
        replaces the slot at EVERY composition, even with zero re-decorated
        records (I6-P2, ruling A). A new generation decorates afresh.

        Classification comes from the footprint. Key comparison, decoration
        and pointer composition never hold the install mutex; first complete
        install for the requested view wins. None keeps callers on the live
        view (Axiom 14). No completed record or container is mutated.
        """
        facts = self.footprint_for(live_view)
        with self._mutex:
            slot = self._overlay_slot
            if (
                slot is not None
                and slot[0] is live_view
                and slot[1] == facts.generation[1]
            ):
                return slot[2]
        previous = (slot[2], slot[3]) if slot is not None and slot[1] == facts.generation[1] else None
        decoration = {}
        overlay = self._build_overlay(live_view, facts, previous=previous, decoration=decoration)
        with self._mutex:
            slot = self._overlay_slot
            if slot is not None and slot[0] is live_view and slot[1] == facts.generation[1]:
                return slot[2]
            self._overlay_slot = (live_view, facts.generation[1], overlay, decoration)
        return overlay

    def _build_overlay(self, live_view: Any, facts=None, *, previous=None,
                       decoration=None) -> "ArchiveOverlay | None":
        """Compose visible records, decorating only new or changed keys.

        ``previous`` is the same-generation slot's (overlay, decoration).
        ``decoration`` is an owned output map, completed before slot install:
        per file it holds state, visible ids, root keys and the held records
        with their provenance/AP core. Root groups use the shared unknown-last
        priority key before their export-time and filename ties.
        A non-root's key is its file state;
        a root adds planted parent and priority. None is an unresolved root
        key and is never reusable. No completed container is mutated.

        With no previous decoration this is the fresh oracle too; both paths
        call the one record-decoration kernel. Unchanged files/roots require
        no record walk; changed containers are composed from held pointers.
        """
        facts = self.footprint_for(live_view) if facts is None else facts
        corpus = facts.corpus
        visible_items = []
        for entry in facts.files:
            ids = facts.per_file_ids.get(entry.path, ())
            if not ids or entry.state not in (FILE_STATE_ACTIVE, FILE_STATE_ORPHANED):
                continue
            visible_items.append((entry, ids))
        if not visible_items:
            return None

        # Group planted roots by planted-parent key for the k ordering:
        # ordered by their own in-file priority, then exported_at, then file
        # name; k is the rank; priority = M + 1 + k (§4.2.2).
        root_groups: "dict[Any, list[tuple[ArchiveFileEntry, dict[str, Any]]]]" = {}
        for entry, _ids in visible_items:
            membership = facts.per_file_membership[entry.path]
            for uid in entry.root_ids:
                if uid in membership:
                    root_groups.setdefault(entry.planted_parent_id, []).append(
                        (entry, corpus[entry.path]["records_by_id"][uid])
                    )

        priorities: "dict[str, int]" = {}
        unresolved = set()
        for members in root_groups.values():
            parent_key = members[0][0].planted_parent_id
            m = facts.sibling_max[parent_key or ""]
            from .cache_index import Unresolved, index_facts
            if isinstance(m, Unresolved):
                unresolved.add(parent_key)
                m = _archive_sibling_max(live_view, index_facts(live_view, ARCHIVE_TOPOLOGY), parent_key)
            ordered = sorted(
                members,
                key=lambda pair: (
                    node_priority_key(pair[1]),
                    pair[0].exported_at,
                    pair[0].name,
                ),
            )
            for k, (item, record) in enumerate(ordered):
                priorities[str(record.get("id"))] = m + 1 + k

        old_overlay, old_decoration = previous if previous is not None else (None, {})
        decoration = {} if decoration is None else decoration
        unchanged = old_overlay is not None and len(visible_items) == len(old_decoration)
        for entry, ids in visible_items:
            roots = {
                uid: (None if entry.planted_parent_id in unresolved else
                      (entry.state, entry.planted_parent_id, priorities[uid]))
                for uid in entry.root_ids if uid in facts.per_file_membership[entry.path]
            }
            old = old_decoration.get(entry.path)
            if (old is not None and old[0] == entry.state and (old[1] is ids or old[1] == ids)
                    and old[2] == roots and all(key is not None for key in roots.values())):
                decoration[entry.path] = old
                continue
            unchanged = False
            held = {}
            for uid in ids:
                key = roots.get(uid, (entry.state,))
                old_key = old[2].get(uid, (old[0],)) if old is not None else None
                if old is not None and key is not None and key == old_key and uid in old[3]:
                    held[uid] = old[3][uid]
                else:
                    held[uid] = _decorate_archive_record(
                        corpus[entry.path]["records_by_id"][uid], entry, priorities.get(uid, 0)
                    )
            decoration[entry.path] = (entry.state, ids, roots, held)

        if unchanged:
            return ArchiveOverlay(
                live_view=live_view, records=old_overlay.records, by_id=old_overlay.by_id,
                visible_ids=old_overlay.visible_ids, ap_index=old_overlay.ap_index,
                provenance=old_overlay.provenance, files=facts.files,
                store_generation=facts.generation[1], planted_chains=facts.planted_chains,
                elided_ids=old_overlay.elided_ids,
            )

        records: "list[dict[str, Any]]" = []
        by_id: "dict[str, dict[str, Any]]" = {}
        visible_ids: "set[str]" = set()
        ap_index: "dict[str, list[str]]" = {}
        provenance: "dict[str, dict[str, Any]]" = {}
        elided_ids = []

        for entry, ids in visible_items:
            held = decoration[entry.path][3]
            for record_id in ids:
                overlay_record, record_provenance, core = held[record_id]
                records.append(overlay_record)
                by_id[record_id] = overlay_record
                visible_ids.add(record_id)
                provenance[record_id] = record_provenance
                from .archive_context import ARCHIVE_ELISION_KEY
                if ARCHIVE_ELISION_KEY in overlay_record:
                    elided_ids.append(record_id)
                if core is not None:
                    ap_index.setdefault(core, []).append(record_id)

        return ArchiveOverlay(
            live_view=live_view,
            records=tuple(records),
            by_id=by_id,
            visible_ids=frozenset(visible_ids),
            ap_index=ap_index,
            provenance=provenance,
            files=facts.files,
            store_generation=facts.generation[1],
            planted_chains=facts.planted_chains,
            elided_ids=tuple(elided_ids),
        )

    def _entries_for(
        self, live_view: Any, parsed: "list[dict[str, Any]]"
    ) -> "tuple[ArchiveFileEntry, ...]":
        """One inventory row per parsed file — active, orphaned, dormant,
        superseded, skipped and unreadable alike (the §5.12 inventory lists
        EVERY file, also when no archive is visible and the overlay itself
        is ``None``). Original root/parent names come from the generation's
        per-file record directories. Deterministic (sorted-path order, G9).
        """

        live_nodes = (
            live_view.nodes_by_id if live_view is not None else {}
        )
        entries: "list[ArchiveFileEntry]" = []
        for item in parsed:
            state = item["state"] or FILE_STATE_SUPERSEDED
            root_ap_id = ""
            root_id = item["root_ids"][0] if item["root_ids"] else None
            if root_id:
                record = item.get("records_by_id", {}).get(root_id)
                if record is not None:
                    root_ap_id = _record_ap_core(record.get("name")) or ""
            planted_under_name: "str | None" = None
            planted_parent_id = item.get("planted_parent_id")
            if planted_parent_id:
                live_parent = live_nodes.get(planted_parent_id)
                if isinstance(live_parent, Mapping):
                    planted_under_name = str(
                        live_parent.get("name") or live_parent.get("nm") or ""
                    )
                else:
                    # An archived parent: the ORIGINAL record name from the
                    # file that holds it (the inventory names the record as
                    # stored — the 📦 mark is a render-side behaviour).
                    for other in parsed:
                        if planted_parent_id in other.get("visible_membership", ()):
                            record = other["records_by_id"][planted_parent_id]
                            planted_under_name = str(record.get("name") or record.get("nm") or "")
                        if planted_under_name is not None:
                            break
            entries.append(
                ArchiveFileEntry(
                    name=item["name"],
                    path=item["path"],
                    state=state,
                    reason=item["reason"] or "",
                    archive_name=item["archive_name"],
                    exported_at=item["exported_at"],
                    scope=item["scope"],
                    root_ids=tuple(item["root_ids"]),
                    node_count=item["node_count"],
                    visible_count=len(item.get("visible_ids") or ()),
                    planted_parent_id=planted_parent_id,
                    source_parent_id=item["source_parent_id"],
                    mount_parent_id=item["mount_parent_id"],
                    root_ap_id=root_ap_id,
                    planted_under_name=planted_under_name,
                )
            )
        return tuple(entries)

    def inventory(self, live_view: Any = None) -> "list[ArchiveFileEntry]":
        """Every parsed file as one inventory row, whatever its state (§5.12).

        Unlike :meth:`overlay_for` (which returns ``None`` when nothing is
        visible, Axiom 14), the inventory always lists the whole folder —
        dormant, superseded, skipped and unreadable rows included.  With no
        ``live_view`` the current operation's pinned view is used; without
        any populated cache this raises (the verb is cache-backed; E13).
        Never writes.
        """
        self.ensure_loaded()
        if live_view is None:
            from .coherence.operation_cache import current_operation_cache

            snapshot = current_operation_cache(required=False)
            live_view = snapshot.view if snapshot is not None else None
        if live_view is None:
            raise RuntimeError(
                "archive inventory: no populated /nodes-export cache is "
                "available (call system.cache.refresh and retry)."
            )
        return list(self.footprint_for(live_view).files)

    def mount_target(self, archive: str) -> "dict[str, Any] | None":
        """The named file's mount facts (§U3 D5): ``{"name", "path",
        "document", "scope", "mount_parent_id", "reason"}`` or ``None``
        when no file of that name is listed.  The document is the store's
        parsed document — :func:`with_mount_parent` never mutates it."""

        self.ensure_loaded()
        with self._mutex:
            for path, parsed in sorted(self._parsed.items()):
                if parsed["name"] == archive:
                    return {
                        "name": parsed["name"],
                        "path": path,
                        "document": parsed["document"],
                        "scope": parsed["scope"],
                        "mount_parent_id": parsed["mount_parent_id"],
                        "reason": parsed.get("reason") or "",
                    }
            return None

    def holding_archive_of(self, record_id: str) -> "tuple[str, str] | None":
        """``(path, name)`` of the archive whose VISIBLE record is
        ``record_id`` (for the current live generation), or None — the
        mount verb's inside-self and cycle checks' first question."""

        try:
            self.ensure_loaded()
            from .coherence.operation_cache import current_operation_cache

            snapshot = current_operation_cache(required=False)
            live_view = snapshot.view if snapshot is not None else None
            if live_view is None:
                return None
            facts = self.footprint_for(live_view)
            path = facts.visible_ids.get(str(record_id))
            if path is not None:
                return (path, next(entry.name for entry in facts.files if entry.path == path))
            return None
        except Exception:  # noqa: BLE001 - the check never raises
            return None

    def mount_cycle_check(
        self, archive_path: str, parent_id: str
    ) -> "str | None":
        """The §5.11 cycle check: would planting ``archive_path``'s root
        under ``parent_id`` close a cycle?

        Walks the merged live+archived ancestor chain OF ``parent_id``
        (the same edges :func:`_planted_chains` walks); when the chain
        reaches a visible record of ``archive_path`` itself, the mount
        would make the archive an ancestor of its own root.  Returns the
        NAME of the first other archive on that chain (the §5.11
        ``{other}``), or ``None``.  Never raises; never writes.
        """

        try:
            self.ensure_loaded()
            from .coherence.operation_cache import current_operation_cache

            snapshot = current_operation_cache(required=False)
            live_view = snapshot.view if snapshot is not None else None
            if live_view is None:
                return None
            facts = self.footprint_for(live_view)
            live_nodes = live_view.nodes_by_id
            names = {entry.path: entry.name for entry in facts.files}
            node: "str | None" = str(parent_id)
            visited: "set[str]" = set()
            first_other: "str | None" = None
            hops = 0
            while node and node not in visited and hops < 100000:
                visited.add(node)
                holder = facts.visible_ids.get(node)
                if holder is not None:
                    if holder == archive_path:
                        return first_other or names[holder]
                    if first_other is None:
                        first_other = names[holder]
                live = live_nodes.get(node)
                if isinstance(live, Mapping):
                    parent = live.get("parent_id") or live.get("parentId")
                elif node in facts.root_planting:
                    parent = facts.root_planting[node]
                else:
                    if node not in facts.archive_parents:
                        break
                    parent = facts.archive_parents[node]
                node = str(parent) if parent else None
                hops += 1
            return None
        except Exception:  # noqa: BLE001 - the check never raises
            return None

    def write_mount_parent(self, archive: str, parent_id: "str | None") -> dict:
        """The ONE sanctioned archive-file edit (§5.11, §U3 D5).

        Re-read the complete original pinned by whole-file hash; a slim
        resident document is never a serialization source.
        ``with_mount_parent`` composes the new document (``nodes`` untouched,
        so ``nodes_sha256`` stays valid) → ``serialize_archive`` → the new
        bytes must re-parse to the new document → ``atomic_write_text`` →
        read back and demand byte identity.  Returns ``{"path",
        "mount_parent_id", "previous_mount_parent_id", "verified"}``;
        ``verified`` is False when the read-back differed (the file is left
        in place, UNVERIFIED — §5.11).  Raises ``FileNotFoundError`` /
        ``OSError`` from the store's own parsed state when the file is gone
        or unwritable. An original-load/hash failure raises ArchiveError
        before any write; the caller still owns the §5.11 refusal checks.
        After a verified write its already verified document
        and read-back bytes update the catalog in one generation. The next
        ``ensure_loaded`` still refreshes the resident corpus as before.
        """
        self.ensure_loaded()
        with self._mutex:
            target = None
            for path, parsed in sorted(self._parsed.items()):
                if parsed["name"] == archive:
                    target = parsed
                    break
            if target is None:
                raise FileNotFoundError(f"no archive file named {archive!r}")
            document = target["document"]
            if document is None:
                raise ValueError(f"archive file {archive!r} is unreadable")
            path = target["path"]
            previous = target["mount_parent_id"]
        # Resident records may be stubs. Only the complete verified original
        # may reach serialization, even when the mount itself changes no notes.
        document = self._read_original_document(path, target["sha256"])
        new_document = with_mount_parent(document, parent_id)
        serialized = serialize_archive(new_document)
        reparsed = parse_archive(serialized.encode("utf-8"), nest=_archive_nest)
        if reparsed != new_document:
            return {
                "path": path,
                "mount_parent_id": parent_id,
                "previous_mount_parent_id": previous,
                "verified": False,
            }
        atomic_write_text(path, serialized)
        with open(path, "rb") as handle:
            read_back = handle.read()
        if read_back == serialized.encode("utf-8"):
            try:
                if not self.catalog.install_written_file(path, new_document, read_back, os.stat(path)):
                    logging.getLogger(__name__).warning("Archive mount verified; catalog update deferred: %s", path)
            except Exception as exc:  # the verified archive remains authoritative
                logging.getLogger(__name__).warning("Archive mount verified; catalog update failed: %s", exc)
        return {
            "path": path,
            "mount_parent_id": parent_id,
            "previous_mount_parent_id": previous,
            "verified": read_back == serialized.encode("utf-8"),
        }

    # -- lookups -------------------------------------------------------------

    def all_ap_cores(self) -> "Mapping[str, str]":
        """Every AP core any readable archive file carries → its file path.

        Read once per allocation, before the lock (§4.9); whatever the
        files' states (dormant, skipped, superseded included); an
        ``unreadable`` file contributes nothing (E42). The installed mapping
        is read-only and replaced on corpus changes, never copied per call.
        """
        self.ensure_loaded()
        with self._mutex:
            return self._all_cores

    def lookup(
        self,
        supplied: str,
        kind: str,
        *,
        live_view: Any = None,
        exact_only: bool = False,
    ) -> Any:
        """Would an active (or orphaned) archive answer this handle?

        ``kind="uuid"``: an exact visible id, or — unless ``exact_only`` —
        a UNIQUE visible id with the supplied (hyphen-normalized, ≥ 8 hex)
        prefix.  ``kind="ap"``: the core in the visible ``ap_index``.
        Returns the matched uuid (or uuid list for ``ap``), else None.
        Never raises.
        """
        try:
            facts = self.footprint_for(live_view) if live_view is not None else None
            if facts is None or _archive_priorities_deferred(facts):
                return None
            if kind == "uuid":
                return _lookup_uuid(facts, supplied, exact_only=exact_only)
            if kind == "ap":
                return _lookup_ap(facts, supplied)
            return None
        except Exception:  # noqa: BLE001 - the gate's lookup never raises
            return None

    def miss_lookup(
        self,
        supplied: str,
        kind: str,
        *,
        live_view: Any = None,
        exact_only: bool = False,
    ) -> "tuple[str | None, dict[str, Any] | None]":
        """``(uuid, provenance)`` for the archive-aware miss texts (§4.7.2).

        The same match the gate's :meth:`lookup` makes, plus the matched
        record's provenance (which file, which export date) so the §5.2–§5.3
        texts can name them.  ``(None, None)`` on any miss.  Never raises.
        """
        try:
            facts = self.footprint_for(live_view) if live_view is not None else None
            if facts is None or _archive_priorities_deferred(facts):
                return None, None
            if kind == "uuid":
                uuid_hit = _lookup_uuid(facts, supplied, exact_only=exact_only)
            elif kind == "ap":
                uuids = _lookup_ap(facts, supplied) or []
                uuid_hit = uuids[0] if uuids else None
            else:
                return None, None
            if not uuid_hit:
                return None, None
            return uuid_hit, facts.provenance_for(uuid_hit)
        except Exception:  # noqa: BLE001 - the miss text never raises
            return None, None

    def ap_hint_facts(self, live_view: Any = None) -> "dict[str, Any]":
        """The §5.4 hint facts for one live view: ``{"state", "folder", "n"}``.

        ``state="A"`` when no folder is configured; ``"C"`` when the folder
        could not be resolved/listed or at least one file is ``unreadable``;
        else ``"B"`` with ``n`` = the number of files in state ``active`` or
        ``orphaned`` for this live generation, from the carried footprint
        without building a decorated overlay.
        Never raises.
        """
        try:
            self.ensure_loaded()
            with self._mutex:
                folder = self._folder_value
                if not folder:
                    return {"state": "A", "folder": "", "n": 0}
                if self._folder_reason is not None or any(
                    parsed.get("state") == FILE_STATE_UNREADABLE
                    for parsed in self._parsed.values()
                ):
                    return {"state": "C", "folder": folder, "n": 0}
            facts = self.footprint_for(live_view) if live_view is not None else None
            if facts is not None and _archive_priorities_deferred(facts):
                return {"state": "A", "folder": "", "n": 0}
            n = sum(
                1
                for entry in (facts.files if facts is not None and facts.visible_ids else ())
                if entry.state in (FILE_STATE_ACTIVE, FILE_STATE_ORPHANED)
            )
            return {"state": "B", "folder": folder, "n": n}
        except Exception:  # noqa: BLE001 - the hint never raises
            return {"state": "A", "folder": "", "n": 0}

    def verbatim_subtree_records(
        self,
        archive_file: str,
        uuid: str,
        *,
        live_view: Any = None,
    ) -> "list[dict[str, Any]] | None":
        """The visible records of ONE archive file under ``uuid``, verbatim.

        The derivative copy's source (Axiom 6, §U2): complete ORIGINAL
        records, reloaded by pinned hash when any selected note is elided
        (original names, parents and priorities — no 📦 mark, no
        ``_nexus_archive`` marker) for the subtree rooted at ``uuid``,
        restricted to the records VISIBLE for the current live generation
        (live wins per subtree, shadowing included), in the file's own
        preorder emission order.  Returns owned shallow copies — the store's
        parsed records are never handed out. Per-file id/child directories
        restrict the copy to this subtree rather than rebuilding the file's
        adjacency on every request. ``None`` when the file is
        unknown, not visible for this generation, or ``uuid`` is not one of
        its visible records, or an original could not be restored.
        Never raises and never copies a stub. (The one sanctioned copy that
        READS archived content; it writes nothing.)
        """
        try:
            self.ensure_loaded()
            if live_view is None:
                from .coherence.operation_cache import current_operation_cache

                snapshot = current_operation_cache(required=False)
                live_view = snapshot.view if snapshot is not None else None
            if live_view is None:
                return None
            facts = self.footprint_for(live_view)
            ids = facts.per_file_ids.get(archive_file, ())
            item = facts.corpus.get(archive_file)
            if item is None or not ids:
                return None
            visible = facts.per_file_membership[archive_file]
            by_id = item["records_by_id"]
            if str(uuid) not in visible:
                return None
            children = item["record_children"]
            # Preorder DFS from the root; children in the file's own order —
            # the file's emission IS preorder, so this reproduces it exactly.
            subtree: "list[dict[str, Any]]" = []
            stack = [str(uuid)]
            seen: "set[str]" = set()  # CF-73: a cyclic file can never hang the loop
            while stack:
                rid = stack.pop()
                if rid not in visible or rid in seen:
                    continue
                seen.add(rid)
                subtree.append(dict(by_id[rid]))
                kids = children.get(rid, ())
                for kid in reversed(kids):
                    stack.append(kid)
            from .archive_context import ARCHIVE_ELISION_KEY
            if any(ARCHIVE_ELISION_KEY in record for record in subtree):
                originals = self._original_records(
                    archive_file, (record["id"] for record in subtree), item["sha256"],
                )
                subtree = [originals[record["id"]] for record in subtree]
            return subtree
        except Exception:  # noqa: BLE001 - the copy source never raises
            return None


def _visible_records_of(
    item: "dict[str, Any]", claimed: "set[str]"
) -> "tuple[list[str], list[dict[str, Any]]]":
    """The records of one candidate file visible under ``claimed`` (§4.2.1).

    A record is visible iff its own id and the id of every in-file ancestor
    (walking ``parent_id``/``parentId`` within the file up to its root) are
    not in ``claimed``.  A record whose in-file parent is invisible is
    invisible.
    """
    document = item["document"]
    nodes = document["nodes"]
    in_file_ids = {str(record.get("id")) for record in nodes}
    in_file_parent = {
        str(record.get("id")): (record.get("parent_id") or record.get("parentId"))
        for record in nodes
    }
    verdicts: "dict[str, bool]" = {}

    def _visible(record_id: str) -> bool:
        cached = verdicts.get(record_id)
        if cached is not None:
            return cached
        verdicts[record_id] = False  # cycle guard
        parent = in_file_parent.get(record_id)
        chain_visible = True
        if parent and str(parent) in in_file_ids:
            chain_visible = _visible(str(parent))
        result = bool(chain_visible) and record_id not in claimed
        verdicts[record_id] = result
        return result

    visible_records = [record for record in nodes if _visible(str(record.get("id")))]
    return [str(record.get("id")) for record in visible_records], visible_records


def _planted_chains(
    parsed: "list[dict[str, Any]]", live_view: Any, *,
    archive_parents=None, root_planting=None, paths=None,
) -> "dict[str, frozenset]":
    """Per visible archive: its planted-parent chain (§5.5, E16).

    The chain of one archive is the set containing its planted parent and
    EVERY ancestor of that parent in the merged live+archived universe: a
    live node's parent is its live parent; an archived record's parent is
    its in-file parent, except a file's root, whose parent in the merged
    universe is that file's own planted parent (the overlay re-parents
    roots).  The §5.5 footer counts an archive when one of the operation's
    recorded scope roots is in this chain. The footprint owns these chains;
    a carry can hand its id-only archived edges and just the affected files.
    """

    live_nodes = live_view.nodes_by_id if live_view is not None else {}
    if archive_parents is None:
        archive_parents, root_planting = {}, {}
        for item in parsed:
            if item["state"] in (FILE_STATE_ACTIVE, FILE_STATE_ORPHANED):
                for record in item.get("visible_records") or ():
                    parent = record.get("parent_id") or record.get("parentId")
                    archive_parents[str(record.get("id"))] = str(parent) if parent else None
                for rid in item["root_ids"]:
                    root_planting[str(rid)] = item.get("planted_parent_id")
    chains: "dict[str, frozenset]" = {}
    for item in parsed:
        if item["state"] not in (FILE_STATE_ACTIVE, FILE_STATE_ORPHANED):
            continue
        if paths is not None and item["path"] not in paths:
            continue
        chain: "set[str]" = set()
        node: "str | None" = item.get("planted_parent_id")
        hops = 0
        while node and hops < 100000:
            if node in chain:
                break  # a planting cycle is broken at planting; belt only
            chain.add(node)
            live = live_nodes.get(node)
            if isinstance(live, Mapping):
                parent = live.get("parent_id") or live.get("parentId")
            elif node in root_planting:
                parent = root_planting[node]
            else:
                if node not in archive_parents:
                    break
                parent = archive_parents[node]
            node = str(parent) if parent else None
            hops += 1
        if chain:
            chains[item["path"]] = frozenset(chain)
    return chains


def _find_cycle_files(edges: "dict[str, str]") -> "list[str]":
    """Every file on any planted-parent cycle (E5), deterministically."""
    cyclic: "set[str]" = set()
    for start in sorted(edges):
        path: "list[str]" = []
        seen: "set[str]" = set()
        node: "str | None" = start
        while node is not None and node in edges:
            if node in seen:
                cycle_start = path.index(node)
                cyclic.update(path[cycle_start:])
                break
            seen.add(node)
            path.append(node)
            node = edges[node]
    return sorted(cyclic)


def _cycle_members(edges: "dict[str, str]", member: str) -> "list[str]":
    """The files sharing a cycle with ``member`` (for the reason string)."""
    cyclic: "set[str]" = set()
    for start in sorted(edges):
        path: "list[str]" = []
        seen: "set[str]" = set()
        node: "str | None" = start
        while node is not None and node in edges:
            if node in seen:
                cycle_start = path.index(node)
                cycle = path[cycle_start:]
                if member in cycle:
                    cyclic.update(cycle)
                break
            seen.add(node)
            path.append(node)
            node = edges[node]
    return sorted(cyclic)


def _archive_marked_name(
    raw_name: Any,
    split_leading_ap_handle: Callable[[str], "dict[str, Any]"],
    insert_leading_name_emojis: Callable[..., "tuple[str, str, str]"],
) -> str:
    """The 📦-marked overlay name (§4.2.2): 📦 inserted into the ordinary
    title through the ONE existing emoji policy, after any AP handle."""

    name = (
        raw_name
        if isinstance(raw_name, str)
        else ("" if raw_name is None else str(raw_name))
    )
    parts = split_leading_ap_handle(name)
    token = parts.get("token") or ""
    decoration = parts.get("decoration") or ""
    title = parts.get("title") or ""
    new_title, _run, _added = insert_leading_name_emojis(
        title, "📦", position="prepend"
    )
    if token:
        return f"{decoration}{token} {new_title}"
    return new_title


def _lookup_uuid(
    footprint: ArchiveFacts, supplied: str, *, exact_only: bool
) -> "str | None":
    """Query the normalized directory: exact first, else one unique prefix.

    A normalization tie keeps the old raw-id lexical winner; prefix work is
    bounded by matching ids, never a sort of the entire visible corpus.
    """
    if not isinstance(supplied, str) or not supplied:
        return None
    needle = supplied.replace("-", "").lower()
    if len(needle) < 8:
        return None
    exact = footprint.normalized_ids.between((needle, ""), (needle + "\0", ""))
    hit = next(exact, None)
    if hit is not None:
        return hit[1]
    if exact_only:
        return None
    matches = footprint.normalized_ids.between((needle, ""), (needle + chr(0x10FFFF), ""))
    first = next(matches, None)
    if first is not None and next(matches, None) is None:
        return first[1]
    return None


def _lookup_ap(footprint: ArchiveFacts, supplied: str) -> "list[str] | None":
    """The requested visible AP posting as an owned sorted list, or None."""
    if not isinstance(supplied, str) or not supplied:
        return None
    from .client.api_client_nexus import _normalize_ap_id_input

    core = _normalize_ap_id_input(supplied)
    if core is None:
        return None
    uuids = footprint.ap_index.get(core)
    if uuids:
        return sorted(uuids)
    return None


# ---------------------------------------------------------------------------
# The one production accessor + the test seam (§4.1.1)
# ---------------------------------------------------------------------------

_ARCHIVE_STORE: "ArchiveStore | None" = None
_ARCHIVE_STORE_LOCK = threading.Lock()


def get_archive_store() -> ArchiveStore:
    """The ONE production ArchiveStore (created on first use)."""
    global _ARCHIVE_STORE
    with _ARCHIVE_STORE_LOCK:
        if _ARCHIVE_STORE is None:
            _ARCHIVE_STORE = ArchiveStore()
        return _ARCHIVE_STORE


def set_archive_store_for_tests(store: "ArchiveStore | None") -> None:
    """Install (or clear) a test store; restore with ``None`` (the fixture)."""

    global _ARCHIVE_STORE
    with _ARCHIVE_STORE_LOCK:
        _ARCHIVE_STORE = store


# ---------------------------------------------------------------------------
# The carried archive family. No source records or views live in these facts.
# ---------------------------------------------------------------------------

from .cache_index import TOPOLOGY, FactMap, UNRESOLVED, Unresolved, node_priority_key, register_family

ARCHIVE_TOPOLOGY = "topology:ARCHIVE_OR:RAW"


def _archive_parent_bucket(record):
    if record is None:
        return None
    parent = record.get("parent_id") or record.get("parentId")
    # Planted ids are strings. Falsy raw parents ALL belong to the top bucket;
    # truthy non-string parents cannot equal a planted string or None.
    return (parent or "") if not parent or isinstance(parent, str) else None


# @beacon[
#   id=nexus-archives@build-archive-topology,
#   role=archive sibling topology fresh build,
#   slice_labels=mci-cache-index,nexus--archives,
#   kind=ast,
#   comment=Builds archive sibling adjacency with the exact raw-OR rule including every falsy-parent node in one top bucket. Keeps source order and ids only; other topology variants drop this bucket and cannot serve this reader.,
# ]
def _build_archive_topology(view, deps):
    children = {}
    for uid, record in view.nodes_by_id.items():
        parent = _archive_parent_bucket(record)
        if parent is not None:
            children.setdefault(parent, []).append(uid)
    return FactMap.from_items((parent, tuple(ids)) for parent, ids in children.items())


# @beacon[
#   id=nexus-archives@carry-archive-topology,
#   role=archive sibling topology carry,
#   slice_labels=mci-cache-index,nexus--archives,
#   kind=ast,
#   comment=Patches changed raw-OR sibling buckets with constant-time add/remove membership including the falsy-parent top bucket. Ordered traversal source-rank restoration and unrelated-note sharing remain unchanged; wide archive carries do not rescan change tuples per id.,
# ]
def _carry_archive_topology(base, changes, deps, view, base_view):
    """Only changed raw-OR buckets; unlike OR_TRUTHY, keep falsy parents."""
    subtract, append, affected = {}, {}, set()
    ranks = deps[TOPOLOGY].source_ranks
    for uid in (*changes.adds, *changes.removes, *changes.replaced):
        old = _archive_parent_bucket(base_view.nodes_by_id.get(uid))
        new = _archive_parent_bucket(view.nodes_by_id.get(uid))
        if uid in changes.added_ids or uid in changes.removed_ids or old != new:
            if old is not None:
                subtract.setdefault(old, set()).add(uid)
                affected.add(old)
            if new is not None:
                append.setdefault(new, []).append(uid)
                affected.add(new)
    for uid in changes.reordered:
        parent = _archive_parent_bucket(view.nodes_by_id[uid])
        if parent is not None:
            affected.add(parent)
    result = base
    for parent in affected:
        ids = [uid for uid in base.get(parent, ()) if uid not in subtract.get(parent, ())]
        ids.extend(append.get(parent, ()))
        ids.sort(key=ranks.__getitem__)
        result = result.set(parent, tuple(ids)) if ids else result.discard(parent)
    return result


def _archive_sibling_max(view, topology, parent):
    best = -1
    for uid in topology.get(parent or "", ()):
        record = view.nodes_by_id[uid]
        priority = record.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, (int, float)):
            continue
        best = max(best, int(priority))
    return best


def _archive_max_cell(view, topology, parent):
    try:
        return _archive_sibling_max(view, topology, parent)
    except Exception:
        return UNRESOLVED


def _archive_priorities_deferred(facts):
    """Preserve the old lookup/hint failure scope without decorating records."""
    return any(isinstance(value, Unresolved) for value in facts.sibling_max.values())


def _archive_generation():
    store = get_archive_store()
    # Store identity namespaces generations when tests replace the singleton.
    return (store._generation_identity, store._store_generation)


def _archive_markers(view, membership):
    from .archive_context import is_archive_record
    ids = [uid for uid in membership if is_archive_record(view.nodes_by_id[uid])]
    return (FactMap.from_items((uid, True) for uid in ids),
            FactMap.from_items(((str(uid).replace("-", ""), uid), uid) for uid in ids))


def _archive_components(corpus):
    """Per-generation overlap incidence; only a shared id can propagate shadowing."""
    parents = {path: path for path in corpus}
    def root(path):
        while parents[path] != path:
            path = parents[path]
        return path
    owners = {}
    for path, item in corpus.items():
        for uid in item["records_by_id"]:
            if uid in owners:
                parents[root(path)] = root(owners[uid])
            else:
                owners[uid] = path
    groups = {}
    for path in corpus:
        groups.setdefault(root(path), set()).add(path)
    frozen = {key: frozenset(paths) for key, paths in groups.items()}
    return FactMap.from_items((uid, frozen[root(path)]) for uid, path in owners.items())


def _compose_archive(store, view, deps, *, markers=None):
    with store._mutex:
        corpus, generation = store._parsed, store._store_generation
    parsed = store._classify(view, live_ids=deps["identity"].membership, corpus=corpus)
    entries = store._entries_for(view, parsed)
    visible, per_file, per_membership, parents, roots, ap = {}, {}, {}, {}, {}, {}
    archive_ids, parent_ids, sibling_parents = set(), set(), set()
    for item in parsed:
        archive_ids.update(str(record.get("id")) for record in (item.get("document") or {}).get("nodes", ()))
        parent = item["mount_parent_id"] or item["source_parent_id"]
        if parent:
            parent_ids.add(parent)
        ids = tuple(item.get("visible_ids") or ())
        if not ids:
            continue
        per_file[item["path"]] = ids
        per_membership[item["path"]] = item["visible_membership"]
        for record in item["visible_records"]:
            uid = str(record.get("id"))
            visible[uid] = item["path"]
            parent = record.get("parent_id") or record.get("parentId")
            parents[uid] = str(parent) if parent else None
            core = _record_ap_core(record.get("name"))
            if core is not None:
                ap.setdefault(core, []).append(uid)
            if uid in item["root_ids"]:
                sibling_parents.add(item["planted_parent_id"] or "")
        for uid in item["root_ids"]:
            roots[uid] = item.get("planted_parent_id")
    chains = _planted_chains(parsed, view, archive_parents=parents, root_planting=roots)
    chain_files = {}
    for path, chain in chains.items():
        for uid in chain:
            chain_files.setdefault(uid, set()).add(path)
    if markers is None:
        markers = _archive_markers(view, deps["identity"].membership)
    return ArchiveFacts(
        generation=(store._generation_identity, generation), corpus=MappingProxyType(corpus), files=entries,
        per_file_ids=FactMap.from_items(per_file.items()), per_file_membership=FactMap.from_items(per_membership.items()),
        visible_ids=FactMap.from_items(visible.items()),
        normalized_ids=FactMap.from_items(((uid.replace("-", "").lower(), uid), uid) for uid in visible),
        ap_index=FactMap.from_items((core, tuple(sorted(ids))) for core, ids in ap.items()),
        marked_ids=markers[0], marked_directory=markers[1], archive_ids=frozenset(archive_ids), parent_ids=frozenset(parent_ids),
        record_components=_archive_components(corpus),
        archive_parents=FactMap.from_items(parents.items()), root_planting=FactMap.from_items(roots.items()),
        planted_chains=FactMap.from_items(chains.items()),
        chain_files=FactMap.from_items((uid, frozenset(paths)) for uid, paths in chain_files.items()),
        sibling_max=FactMap.from_items((parent, _archive_max_cell(view, deps[ARCHIVE_TOPOLOGY], parent or None)) for parent in sibling_parents),
    )


def _carry_archive_visibility(base, changes, deps, view, store):
    """Reclassify changed overlap components; plant the resulting file facts.

    Unchanged files lend their immutable id tuples/membership. Record reads
    and directory edits are restricted to components touched by a live
    membership change, never the unrelated archive corpus or live account.
    """
    paths = set()
    for uid in (*changes.adds, *changes.removes):
        paths.update(base.record_components.get(uid, ()))
    parsed = store._classify(view, live_ids=deps["identity"].membership,
                             corpus=base.corpus, previous=base, affected=paths)
    files = store._entries_for(view, parsed)
    per_file, per_membership = base.per_file_ids, base.per_file_membership
    visible, normalized, parents, ap = base.visible_ids, base.normalized_ids, base.archive_parents, base.ap_index
    new_owners, touched = {}, set()
    for item in parsed:
        if item["path"] not in paths:
            continue
        ids = tuple(item.get("visible_ids") or ())
        touched.update(per_file.get(item["path"], ()))
        touched.update(ids)
        new_owners.update((uid, item["path"]) for uid in ids)
        per_file = per_file.set(item["path"], ids) if ids else per_file.discard(item["path"])
        per_membership = per_membership.set(item["path"], frozenset(ids)) if ids else per_membership.discard(item["path"])
    affected_chains = set()
    for uid in touched:
        old_path, new_path = base.visible_ids.get(uid), new_owners.get(uid)
        if old_path == new_path:
            continue
        affected_chains.update(base.chain_files.get(uid, ()))
        for path, add in ((old_path, False), (new_path, True)):
            if path is None:
                continue
            record = base.corpus[path]["records_by_id"][uid]
            core = _record_ap_core(record.get("name"))
            if core is not None:
                ids = set(ap.get(core, ()))
                ids.add(uid) if add else ids.discard(uid)
                ap = ap.set(core, tuple(sorted(ids))) if ids else ap.discard(core)
        key = (uid.replace("-", "").lower(), uid)
        if new_path is None:
            visible, normalized, parents = visible.discard(uid), normalized.discard(key), parents.discard(uid)
        else:
            record = base.corpus[new_path]["records_by_id"][uid]
            parent = record.get("parent_id") or record.get("parentId")
            visible, normalized = visible.set(uid, new_path), normalized.set(key, uid)
            parents = parents.set(uid, str(parent) if parent else None)
    roots = base.root_planting
    old_files = {entry.path: entry for entry in base.files}
    sibling_parents = set()
    for entry in files:
        old = old_files[entry.path]
        ids = per_membership.get(entry.path, frozenset())
        old_ids = base.per_file_membership.get(entry.path, frozenset())
        for uid in entry.root_ids:
            if ids:
                roots = roots.set(uid, entry.planted_parent_id)
            else:
                roots = roots.discard(uid)
            if (uid in ids) != (uid in old_ids) or old.planted_parent_id != entry.planted_parent_id:
                affected_chains.add(entry.path)
                affected_chains.update(base.chain_files.get(uid, ()))
            if uid in ids:
                sibling_parents.add(entry.planted_parent_id or "")
    maxima = base.sibling_max
    for parent in tuple(maxima):
        if parent not in sibling_parents:
            maxima = maxima.discard(parent)
    for parent in sibling_parents:
        if parent not in maxima:
            maxima = maxima.set(parent, _archive_max_cell(view, deps[ARCHIVE_TOPOLOGY], parent or None))
    return (replace(base, files=files, per_file_ids=per_file, per_file_membership=per_membership,
                    visible_ids=visible, normalized_ids=normalized, ap_index=ap,
                    archive_parents=parents, root_planting=roots, sibling_max=maxima), affected_chains)


# @beacon[
#   id=nexus-archives@build-archive-facts,
#   role=archive family fresh build,
#   slice_labels=mci-cache-index,nexus--archives,
#   kind=ast,
#   comment=Composes id-only visibility planting directories marker membership and scoped sibling maxima while sharing the generation's immutable corpus parse facts. Borrows identity membership instead of copying live ids; retains no live view or live records and keeps decorated records in the overlay.,
# ]
def _build_archive(view, deps):
    return _compose_archive(get_archive_store(), view, deps)


# @beacon[
#   id=nexus-archives@carry-archive-facts,
#   role=archive family carry,
#   slice_labels=mci-cache-index,nexus--archives,
#   kind=ast,
#   comment=Carries markers ancestor paths parent displays and sibling maxima with persistent maps and shared constant-time add/remove membership. Overlapping archive components alone are reclassified; unrelated writes share the footprint and only corpus-generation changes recompose it under INV-19.,
# ]
def _carry_archive(base, changes, deps, view, base_view):
    from .archive_context import is_archive_record
    store = get_archive_store()
    marked, directory = base.marked_ids, base.marked_directory
    changed_ids = (*changes.adds, *changes.removes, *changes.replaced)
    for uid in changed_ids:
        before = uid in marked
        after = uid in deps["identity"].membership and is_archive_record(view.nodes_by_id[uid])
        if before != after:
            key = (str(uid).replace("-", ""), uid)
            marked = marked.set(uid, True) if after else marked.discard(uid)
            directory = directory.set(key, uid) if after else directory.discard(key)
    if base.generation != (store._generation_identity, store._store_generation):
        return _compose_archive(store, view, deps, markers=(marked, directory))

    affected_paths, max_parents = set(), set()
    if any(uid in base.archive_ids or uid in base.parent_ids for uid in (*changes.adds, *changes.removes)):
        base, affected_paths = _carry_archive_visibility(base, changes, deps, view, store)
    for uid in changed_ids:
        old, new = base_view.nodes_by_id.get(uid), view.nodes_by_id.get(uid)
        if (old or {}).get("parent_id") != (new or {}).get("parent_id") or (old or {}).get("parentId") != (new or {}).get("parentId") or uid in changes.removed_ids:
            affected_paths.update(base.chain_files.get(uid, ()))
        if _archive_parent_bucket(old) != _archive_parent_bucket(new) or (old or {}).get("priority") != (new or {}).get("priority") or type((old or {}).get("priority")) is not type((new or {}).get("priority")) or uid in changes.added_ids or uid in changes.removed_ids:
            max_parents.update(parent for parent in (_archive_parent_bucket(old), _archive_parent_bucket(new))
                               if parent is not None and parent in base.sibling_max)
    files = tuple(
        replace(entry, planted_under_name=str(view.nodes_by_id[entry.planted_parent_id].get("name") or view.nodes_by_id[entry.planted_parent_id].get("nm") or ""))
        if entry.planted_parent_id in changes.replaced and entry.planted_parent_id in view.nodes_by_id else entry
        for entry in base.files
    )
    chains, users = base.planted_chains, base.chain_files
    if affected_paths:
        parsed = [dict(path=entry.path, state=entry.state, planted_parent_id=entry.planted_parent_id) for entry in files]
        new_chains = _planted_chains(parsed, view, archive_parents=base.archive_parents, root_planting=base.root_planting, paths=affected_paths)
        for path in affected_paths:
            old, new = chains.get(path, frozenset()), new_chains.get(path, frozenset())
            for uid in old - new:
                remaining = users[uid] - {path}
                users = users.set(uid, remaining) if remaining else users.discard(uid)
            for uid in new - old:
                users = users.set(uid, users.get(uid, frozenset()) | {path})
            chains = chains.set(path, new) if new else chains.discard(path)
    maxima = base.sibling_max
    for parent in max_parents:
        maxima = maxima.set(parent, _archive_max_cell(view, deps[ARCHIVE_TOPOLOGY], parent or None))
    return replace(base, files=files, marked_ids=marked, marked_directory=directory,
                   planted_chains=chains, chain_files=users, sibling_max=maxima)


register_family(ARCHIVE_TOPOLOGY, build=_build_archive_topology, patch=_carry_archive_topology,
                depends=(TOPOLOGY,), heavy=True)
register_family("archive", build=_build_archive, patch=_carry_archive,
                depends=("identity", ARCHIVE_TOPOLOGY), key_extra=_archive_generation,
                heavy=True, fields=("_nexus_archive",))


# @beacon[
#   id=nexus-archives@load-archive-facts,
#   role=startup archive data worker,
#   slice_labels=mci-cache-index,nexus--archives,
#   kind=ast,
#   comment=Startup's joined empty-Context worker loads the corpus and composes archive facts for the warm-started immutable view handed by lifespan. No Context proof task spawn timeout or refusal; a startup failure is logged by the owner and ordinary reads still compose on demand.,
# ]
def load_archive_facts(view):
    """Load and compose in the owner's data worker, with its explicit view."""
    from .cache_index import index_facts
    store = get_archive_store()
    store.ensure_loaded()
    return index_facts(view, "archive")
