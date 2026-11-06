"""ArchiveStore's derived SQLite catalog (C-1 and W1-U1, revision 4).

ArchiveStore still owns discovery, the format reader and the resident corpus.
This module stores only reduced facts and append-only AP-core memory. Readers
use WAL snapshots, never archive files. The account's existing lifetime writer
guard owns interprocess exclusion; this catalog has one in-process writer lock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE file (
  name TEXT PRIMARY KEY, path TEXT NOT NULL,
  container TEXT NOT NULL CHECK (container IN ('v1','pack','unknown')),
  size INTEGER, mtime_ns INTEGER, sha256 TEXT,
  state TEXT NOT NULL CHECK (state IN ('verified','unreadable','missing','retired')),
  reason TEXT, first_seen_at TEXT NOT NULL, verified_at TEXT) WITHOUT ROWID;
CREATE TABLE unit (
  unit_id INTEGER PRIMARY KEY, unit_key TEXT NOT NULL UNIQUE,
  structural_kind TEXT NOT NULL CHECK (structural_kind IN ('subtree','part','vault')),
  caller_label TEXT, logical_root_id TEXT, part_order TEXT,
  root_ids TEXT NOT NULL, source_parent_id TEXT, source_priority NUMERIC,
  exported_at TEXT NOT NULL, nodes_sha256 TEXT NOT NULL, record_count INTEGER NOT NULL,
  ap_cores TEXT NOT NULL, block TEXT NOT NULL,
  superseded_by TEXT, split_from TEXT, installed_at TEXT NOT NULL, installed_generation INTEGER NOT NULL);
CREATE INDEX unit_by_logical_root ON unit(logical_root_id) WHERE logical_root_id IS NOT NULL;
CREATE INDEX unit_by_caller_label ON unit(caller_label) WHERE caller_label IS NOT NULL;
CREATE TABLE location (
  unit_id INTEGER NOT NULL REFERENCES unit(unit_id), file TEXT NOT NULL REFERENCES file(name),
  container TEXT NOT NULL, byte_offset INTEGER NOT NULL, byte_length INTEGER NOT NULL,
  bytes_sha256 TEXT NOT NULL, mount_parent_id TEXT,
  state TEXT NOT NULL CHECK (state IN ('verified','unreadable','missing','retired')), reason TEXT,
  PRIMARY KEY (unit_id, file, byte_offset)) WITHOUT ROWID;
CREATE INDEX location_by_file ON location(file);
CREATE TABLE record (
  id_norm TEXT NOT NULL, unit_id INTEGER NOT NULL REFERENCES unit(unit_id),
  id TEXT NOT NULL, parent TEXT, core TEXT, name TEXT,
  payload_ordinal INTEGER NOT NULL,
  PRIMARY KEY (id_norm, unit_id), UNIQUE (unit_id, payload_ordinal)) WITHOUT ROWID;
CREATE INDEX record_by_core ON record(core) WHERE core IS NOT NULL;
CREATE TABLE core_memory (
  core TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL,
  first_seen_file TEXT NOT NULL, first_seen_unit TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE memory_gap (file TEXT PRIMARY KEY, reason TEXT NOT NULL, since TEXT NOT NULL) WITHOUT ROWID;
"""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _normalize_id(value):
    return str(value).replace("-", "").lower()


def listing_signature(listing):
    """Hash the shared lister's sorted (name, size, mtime_ns) triples."""
    rows = sorted((name, size, mtime) for name, mtime, size in listing.values())
    return hashlib.sha256(_json(rows).encode("utf-8")).hexdigest()


# @beacon[
#   id=archive-catalog@reduce-document,
#   role=reduce_document: shared verified-document reduction,
#   slice_labels=nexus--archives,
#   kind=ast,
#   comment=Reduces the existing format authority's verified document to C-1 facts and payload ordinals before vault records are dropped; uses the store's AP grammar and retains no notes or parsed document.,
# ]
def reduce_document(document, *, path, name, size, mtime_ns, sha256):
    """Reduce an already verified document before the store drops vault rows.

    Retains neither notes nor the document. Record ordinals follow the parsed
    payload, not a hierarchy walk or UUID sort. AP extraction is the store's
    existing grammar, including its nonstandard historical cores.
    """
    from .archive_store import _record_ap_core
    from .node_archive import archive_mount_parent, archive_scope

    original = document["archive"]
    block = {key: value for key, value in original.items() if key != "mount_parent_id"}
    key_bytes = json.dumps(block, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    nodes = document["nodes"]
    ids = {row["id"] for row in nodes}
    roots = block["root_ids"]
    first_root = next((row for row in nodes if roots and row["id"] == roots[0]), {})
    cores = set()
    records = []
    scope = archive_scope(original)
    for ordinal, row in enumerate(nodes):
        core = _record_ap_core(row.get("name"))
        if core is not None:
            cores.add(core)
        if scope != "vault":
            parent = row.get("parent_id") or row.get("parentId")
            records.append((
                _normalize_id(row["id"]), row["id"], parent if parent in ids else None,
                core, row.get("name"), ordinal,
            ))
    return {
        "path": str(path), "name": name, "size": size, "mtime_ns": mtime_ns,
        "sha256": sha256, "state": "verified", "reason": "",
        "unit_key": hashlib.sha256(key_bytes).hexdigest(),
        "structural_kind": scope, "root_ids": list(roots),
        "source_parent_id": block["source_parent_id"],
        "source_priority": first_root.get("priority"),
        "exported_at": block["exported_at"], "nodes_sha256": block["nodes_sha256"],
        "record_count": block["node_count"], "ap_cores": sorted(cores),
        "block": block, "records": records,
        "mount_parent_id": archive_mount_parent(original),
    }


class CatalogNotReady(RuntimeError):
    def __init__(self, status, reason):
        self.status, self.reason = status, reason
        super().__init__(f"Catalog {status}: {reason}")


class CatalogFailed(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(f"Catalog failed: {reason}")


# @beacon[
#   id=archive-catalog@ArchiveCatalog,
#   role=ArchiveCatalog: derived archive facts and durable AP-core memory,
#   slice_labels=nexus--archives,
#   kind=ast,
#   comment=Owns ArchiveStore's one derived SQLite catalog: atomic listing/install generations and a memory-first background rebuild with resumable runtime-aside cleanup; S1-S8 use WAL snapshots, unopened catalogs attempt discovery and foreground passes never join an active build writer.,
# ]
class ArchiveCatalog:
    """One store-owned catalog; construction performs no filesystem work.

    ``store`` supplies the ONE lister and verifier. ``open`` publishes memory
    generation 1 when rebuilding; the owner schedules ``build_in_background``
    through its empty-Context data-worker mechanism after the resident load.
    Foreground building passes return even before memory publication.
    """

    def __init__(self, store, path=None):
        self.store = store
        self._path = Path(path) if path is not None else None
        self._writer_lock = threading.Lock()
        # Protects connection checkout/close only, never a decision or parse.
        # Readers never take the writer lock or wait for its build transaction.
        self._connection_lock = threading.Lock()
        self._local = threading.local()
        self._connections = {}
        self._status = "building"
        self._reason = "catalog has not been opened"
        self._opened = False
        self._opening = False
        self._published = False
        self._complete = False
        self._needs_rebuild = False
        self._queued = {}
        self._retry_unreadable = True
        self._folder_state = {"folder": "", "reason": None}
        self._progress = {"done": 0, "total": 0}
        self._last_write_failed = None
        self._cleanup_pending = False
        self._background_task = None
        self._build_loop = None
        self._logger = logging.getLogger(__name__)

    @property
    def path(self):
        # Runtime directory creation belongs inside open's failure boundary,
        # not ArchiveStore construction or its resident reader path.
        if self._path is None:
            from .config import get_runtime_base_dir

            self._path = get_runtime_base_dir() / "archive_catalog.sqlite3"
        return self._path

    @property
    def background_task(self):
        """Retained build task, if scheduled; callers own any wait policy."""
        return self._background_task

    def _connect(self, *, readonly=False):
        if readonly:
            conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True,
                                   isolation_level=None, check_same_thread=False)
        else:
            conn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            if not readonly:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = FULL")
                conn.execute("PRAGMA foreign_keys = ON")
            return conn
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def _meta(conn):
        return dict(conn.execute("SELECT key, value FROM meta"))

    @staticmethod
    def _put_meta(conn, values):
        conn.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                         [(key, str(value)) for key, value in values.items()])

    def _close_readers(self):
        # Rebuild publication never renames a file behind a daemon read handle.
        # Active decisions finish on their snapshot; a later pass retries open.
        with self._connection_lock:
            if any(conn.in_transaction for conn in tuple(self._connections.values())):
                return False
            for conn in tuple(self._connections.values()):
                conn.close()
            self._connections.clear()
            return True

    def close(self):
        """Close idle daemon connections (the owner joins its build first)."""
        with self._writer_lock:
            if not self._close_readers():
                raise RuntimeError("catalog has an active read decision")
            self._opened = False
            self._published = False
            self._complete = False

    def _failure(self, exc):
        self._last_write_failed = {"at": _now(), "reason": str(exc)}
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            self._status, self._reason = "building", str(exc)
            self._opened = False
            self._published = False
            self._complete = False
            self._needs_rebuild = True
        elif not self._complete:
            self._status, self._reason = "failed", str(exc)
            self._opened = False
        self._logger.warning("Archive catalog write failed: %s", exc)

    def _memory_from(self, path):
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            rows = list(conn.execute("SELECT core, first_seen_at, first_seen_file, first_seen_unit FROM core_memory"))
            try:
                meta = dict(conn.execute("SELECT key, value FROM meta"))
            except sqlite3.DatabaseError:
                meta = {}
            return rows, meta.get("memory_started_at")
        finally:
            conn.close()

    # @beacon[
    #   id=archive-catalog@open,
    #   role=ArchiveCatalog.open: publish or reopen the catalog,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Attempts initial or failed open and reports runtime failure; nonblocking admission to the one writer lock lets foreground calls return during background publication. Reopens complete facts or publishes carried/salvaged generation 1 with daemon handles closed before rename.,
    # ]
    def open(self):
        """Attempt open without joining an in-progress publication or build.

        An unopened catalog's descriptive ``building`` status is not evidence
        that a worker is running: its first caller must still try the runtime
        path and report failure. The existing writer lock arbitrates that try;
        a foreground caller never waits for another owner's publication.
        """
        if self._opened or self._opening:
            return self._status
        if not self._writer_lock.acquire(blocking=False):
            return self._status
        self._opening = True
        try:
            if self._opened:
                return self._status
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                old_meta = {}
                damaged = self._needs_rebuild
                if self.path.exists() and not damaged:
                    conn = None
                    try:
                        conn = self._connect(readonly=True)
                        result = conn.execute("PRAGMA quick_check").fetchone()[0]
                        if result != "ok":
                            raise sqlite3.DatabaseError(result)
                        old_meta = self._meta(conn)
                    except sqlite3.DatabaseError:
                        damaged = True
                    finally:
                        if conn is not None:
                            conn.close()
                    if (not damaged and old_meta.get("schema_version") == str(SCHEMA_VERSION)
                            and old_meta.get("build_state") == "complete"):
                        self._opened = self._published = True
                        self._complete = True
                        self._status, self._reason = "ready", ""
                        self._cleanup_asides("completed catalog reopened after rebuild")
                        return self._status
                self._status = "building"
                self._complete = False
                self._reason = "rebuilding damaged catalog" if damaged else "building catalog"
                self._published = False
                if not self._close_readers():
                    self._reason = "catalog publication waits for existing read decisions to close"
                    return self._status
                previous = self.path.with_name("archive_catalog.previous.sqlite3")
                damaged_path = self.path.with_name("archive_catalog.damaged.sqlite3")
                sources = [self.path, previous, damaged_path]
                memory, started, carried = {}, None, False
                for source in sources:
                    if not source.exists():
                        continue
                    try:
                        rows, epoch = self._memory_from(source)
                    except (sqlite3.DatabaseError, OSError):
                        continue
                    carried = True
                    if epoch and (started is None or epoch < started):
                        started = epoch
                    for row in rows:
                        current = memory.get(row[0])
                        if current is None or row[1] < current[1]:
                            memory[row[0]] = row
                if self.path.exists():
                    aside = damaged_path if damaged else previous
                    # Checkpoint readable WAL before closing/renaming. Corrupt
                    # databases are salvaged above and need not checkpoint.
                    if not damaged:
                        checkpoint = self._connect()
                        try:
                            checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        finally:
                            checkpoint.close()
                    try:
                        os.replace(self.path, aside)
                    except OSError as exc:
                        self._reason = f"catalog rename will retry on the next pass: {exc}"
                        return self._status
                    for suffix in ("-wal", "-shm"):
                        sidecar = Path(str(self.path) + suffix)
                        if sidecar.exists():
                            os.replace(sidecar, Path(str(aside) + suffix))
                conn = self._connect()
                try:
                    conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                    now = _now()
                    self._put_meta(conn, {
                        "catalog_id": str(uuid.uuid4()), "schema_version": SCHEMA_VERSION,
                        "generation": 1, "committed_at": now, "build_state": "in_progress",
                        "memory_started_at": started if carried and started else now,
                        "memory_carried": "1" if carried else "0", "folder": "",
                        "listed_at": "", "listing_signature": "",
                    })
                    conn.executemany("INSERT INTO core_memory VALUES (?, ?, ?, ?)", memory.values())
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
                self._opened = self._published = True
                self._needs_rebuild = False
            except (sqlite3.DatabaseError, OSError) as exc:
                self._failure(exc)
            return self._status
        finally:
            self._writer_lock.release()
            self._opening = False

    def _verify(self, path, entry):
        name, mtime, size = entry
        parsed = self.store._parse_file(path, name, mtime, size)
        fact = parsed.pop("_catalog_fact", None)
        if fact is not None:
            return fact
        # The store's one verifier owns every refusal and its reason.
        return {"path": path, "name": name, "size": size, "mtime_ns": mtime,
                "sha256": None, "state": "unreadable", "reason": parsed["reason"]}

    @staticmethod
    def _still_current(fact):
        try:
            stat = os.stat(fact["path"])
            return (stat.st_size, stat.st_mtime_ns) == (fact["size"], fact["mtime_ns"])
        except OSError:
            return False

    # @beacon[
    #   id=archive-catalog@install-facts,
    #   role=ArchiveCatalog._install: transaction-local fact installation,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Installs one verified reduction or unreadable file result into the owner's transaction; preserves last-verified hashes payload ordinals and first-install identity while adding but never deleting core memory.,
    # ]
    def _install(self, conn, fact, generation, now):
        name = fact["name"]
        old = conn.execute("SELECT * FROM file WHERE name = ?", (name,)).fetchone()
        if fact["state"] != "verified":
            # sha256 is the whole-file hash as last *verified*, not a hash
            # certifying the damaged/unreadable bytes we have just refused.
            fact = {**fact, "sha256": old["sha256"] if old else None}
        if old is not None and all(old[key] == fact[key] for key in
                ("path", "size", "mtime_ns", "sha256", "state", "reason")):
            return False
        first = old["first_seen_at"] if old else now
        verified = now if fact["state"] == "verified" else (old["verified_at"] if old else None)
        conn.execute("""INSERT INTO file VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET path=excluded.path, container=excluded.container,
            size=excluded.size, mtime_ns=excluded.mtime_ns, sha256=excluded.sha256,
            state=excluded.state, reason=excluded.reason, verified_at=excluded.verified_at""",
            (name, fact["path"], "v1" if fact["state"] == "verified" else (old["container"] if old else "unknown"),
             fact["size"], fact["mtime_ns"], fact["sha256"], fact["state"], fact["reason"], first, verified))
        if fact["state"] != "verified":
            conn.execute("UPDATE location SET state='unreadable', reason=? WHERE file=?", (fact["reason"], name))
            if old is None or old["verified_at"] is None:
                conn.execute("""INSERT INTO memory_gap VALUES (?, ?, ?)
                    ON CONFLICT(file) DO UPDATE SET reason=excluded.reason""", (name, fact["reason"], now))
            return True
        conn.execute("DELETE FROM memory_gap WHERE file=?", (name,))
        key = fact["unit_key"]
        conn.execute("""INSERT OR IGNORE INTO unit (
            unit_key, structural_kind, caller_label, logical_root_id, part_order,
            root_ids, source_parent_id, source_priority, exported_at, nodes_sha256,
            record_count, ap_cores, block, superseded_by, split_from, installed_at, installed_generation)
            VALUES (?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)""",
            (key, fact["structural_kind"], _json(fact["root_ids"]), fact["source_parent_id"],
             fact["source_priority"], fact["exported_at"], fact["nodes_sha256"], fact["record_count"],
             _json(fact["ap_cores"]), _json(fact["block"]), now, generation))
        unit_id = conn.execute("SELECT unit_id FROM unit WHERE unit_key=?", (key,)).fetchone()[0]
        conn.executemany("INSERT OR IGNORE INTO record VALUES (?, ?, ?, ?, ?, ?, ?)",
                         ((row[0], unit_id, *row[1:]) for row in fact["records"]))
        # A replacement changes a location, never the remembered core set.
        conn.execute("DELETE FROM location WHERE file=? AND unit_id!=?", (name, unit_id))
        conn.execute("""INSERT INTO location VALUES (?, ?, 'v1', 0, ?, ?, ?, 'verified', '')
            ON CONFLICT(unit_id, file, byte_offset) DO UPDATE SET
            byte_length=excluded.byte_length, bytes_sha256=excluded.bytes_sha256,
            mount_parent_id=excluded.mount_parent_id, state='verified', reason=''""",
            (unit_id, name, fact["size"], fact["sha256"], fact["mount_parent_id"]))
        conn.executemany("INSERT OR IGNORE INTO core_memory VALUES (?, ?, ?, ?)",
                         ((core, now, name, key) for core in fact["ap_cores"]))
        return True

    def _missing(self, conn, listing):
        present = {entry[0] for entry in listing.values()}
        changed = False
        for row in conn.execute("SELECT name, state FROM file").fetchall():
            if row["name"] in present or row["state"] in ("missing", "retired"):
                continue
            changed = True
            conn.execute("UPDATE file SET state='missing', reason='not in the archive folder listing' WHERE name=?", (row["name"],))
            conn.execute("UPDATE location SET state='missing', reason='not in the archive folder listing' WHERE file=?", (row["name"],))
        # A rename/duplicate needs no permanent missing row if every unit it
        # held has another verified location. A genuinely missing unit stays.
        for row in conn.execute("SELECT name FROM file WHERE state='missing'").fetchall():
            name = row[0]
            units = [r[0] for r in conn.execute("SELECT unit_id FROM location WHERE file=?", (name,))]
            if units and all(conn.execute("SELECT 1 FROM location WHERE unit_id=? AND file!=? AND state='verified'", (uid, name)).fetchone() for uid in units):
                conn.execute("DELETE FROM location WHERE file=?", (name,))
                conn.execute("DELETE FROM file WHERE name=?", (name,))
                conn.execute("DELETE FROM memory_gap WHERE file=?", (name,))
                changed = True
        return changed

    def _commit(self, conn, meta, **values):
        self._put_meta(conn, {"generation": int(meta["generation"]) + 1, "committed_at": _now(), **values})
        conn.commit()

    # @beacon[
    #   id=archive-catalog@sync,
    #   role=ArchiveCatalog.sync: one listing pass and commit,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Consumes the store's existing listing and same-call reductions; attempts unopened catalogs without waiting on publication, then returns if building. Ready verification stays outside the writer lock and one restatted generation installs inside it; retries pending runtime-aside cleanup.,
    # ]
    def sync(self, listing, *, folder=None, reused=None, reason=None):
        """Attempt lazy open, then apply a listing only to a ready catalog.

        ``reused`` contains only same-call facts. An unopened catalog must try
        its runtime path; open's nonblocking admission preserves foreground
        availability even before generation 1 is published. A building pass
        never verifies or waits for the build. A ready pass retries pending
        completed-rebuild aside deletion only.
        """
        folder = str(folder if folder is not None else self.store._folder_provider() or "").strip()
        self._folder_state = {"folder": folder, "reason": reason}
        # A descriptive initial status is not an active build. Once an open
        # owns publication, or memory has been published, return before even
        # attempting the build's writer lock or verifying an archive.
        if self._status == "building" and (self._opening or self._opened):
            self._request_build()
            return self._status
        if not self._opened:
            self.open()
        if self._status != "ready":
            self._request_build()
            return self._status
        if self._cleanup_pending:
            with self._writer_lock:
                self._cleanup_asides("retrying completed rebuild cleanup")
        if not folder or reason is not None:
            return self._status
        signature = listing_signature(listing)
        try:
            with self.read_decision() as read:
                meta = dict(read.meta)
                files = {row["name"]: dict(row) for row in read.conn.execute("SELECT * FROM file")}
            retry = self._retry_unreadable
            queue = dict(self._queued)
            if (meta["folder"] == folder and meta["listing_signature"] == signature
                    and not queue and not (retry and any(row["state"] == "unreadable" for row in files.values()))):
                self._retry_unreadable = False
                return self._status
            facts = []
            for path, entry in listing.items():
                name, mtime, size = entry
                old = files.get(name)
                if (old is not None and old["path"] == path and old["size"] == size
                        and old["mtime_ns"] == mtime and old["state"] != "missing"
                        and name not in queue and not (retry and old["state"] == "unreadable")):
                    continue
                fact = (reused or {}).get(path)
                if fact is None:
                    fact = self._verify(path, entry)
                facts.append(fact)
            with self._writer_lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    current = self._meta(conn)
                    now = _now()
                    changed = False
                    installed = set()
                    stale = False
                    for fact in facts:
                        # A newer E6 report cannot be consumed by verification
                        # that started before that report's commit.
                        if self._queued.get(fact["name"]) is not queue.get(fact["name"]):
                            stale = True
                            continue
                        if not self._still_current(fact):
                            stale = True
                            continue
                        changed |= self._install(conn, fact, int(current["generation"]) + 1, now)
                        installed.add(fact["name"])
                    changed |= self._missing(conn, listing)
                    # Do not certify a listing whose verification raced a copy.
                    listed_signature = "" if stale else signature
                    changed |= current["folder"] != folder or current["listing_signature"] != listed_signature
                    if changed:
                        self._commit(conn, current, folder=folder, listed_at=now, listing_signature=listed_signature)
                    else:
                        conn.rollback()
                    for name in installed:
                        if self._queued.get(name) is queue.get(name):
                            self._queued.pop(name, None)
                    self._retry_unreadable = False
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
        except (CatalogNotReady, CatalogFailed):
            self._request_build()
        except (sqlite3.DatabaseError, OSError) as exc:
            self._failure(exc)
            self._request_build()
        return self._status

    # @beacon[
    #   id=archive-catalog@start-background-build,
    #   role=ArchiveCatalog.start_background_build: post-load scheduling,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Arms the owner's retained empty-Context data-worker build only after the resident startup load; subsequent archive passes can retry failed publication without a timer or foreground build wait.,
    # ]
    def start_background_build(self):
        """Arm builds only after startup's resident load has finished.

        The loop is an explicit scheduling operand. The worker receives only
        this catalog, through the existing joined empty-Context data worker.
        Retrying a failed/open rebuild happens on an archive pass, never a timer.
        """
        import asyncio

        self._build_loop = asyncio.get_running_loop()
        self._spawn_build()
        return self._background_task

    def _request_build(self):
        loop = self._build_loop
        if self._status == "building" and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._spawn_build)

    def _spawn_build(self):
        if self._status != "building" or (self._background_task is not None and not self._background_task.done()):
            return
        from .cache_index import _data_worker
        from .coherence.operation_cache import create_isolated_context_task

        self._background_task = create_isolated_context_task(_data_worker(self.build_in_background))
        self._background_task.add_done_callback(self._build_finished)

    def _build_finished(self, task):
        if not task.cancelled() and task.exception() is not None:
            self._failure(task.exception())

    # @beacon[
    #   id=archive-catalog@build_in_background,
    #   role=ArchiveCatalog.build_in_background: atomic memory-first rebuild,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Runs in the owner's empty-Context data worker after the resident load; one lock and one generation-2 transaction cover listing and one-file-at-a-time verification, then logged runtime-aside cleanup can resume after a crash without reversing the complete commit.,
    # ]
    def build_in_background(self):
        """Build atomically in the worker, then clean only owned runtime asides.

        A cleanup failure leaves the complete generation standing and is
        reported for retry on a later pass or a completed-catalog reopen.
        """
        if not self._opened:
            self.open()
        if self._status != "building" or not self._opened:
            return self._status
        with self._writer_lock:
            try:
                conn = self._connect()
            except (sqlite3.DatabaseError, OSError) as exc:
                self._failure(exc)
                return self._status
            rebuild_reason = self._reason
            try:
                conn.execute("BEGIN IMMEDIATE")
                meta = self._meta(conn)
                if meta["build_state"] == "complete":
                    conn.rollback()
                    self._status, self._reason = "ready", ""
                    self._complete = True
                    return self._status
                folder = str(self.store._folder_provider() or "").strip()
                listing = self.store._list_folder(folder) if folder else {}
                reason = listing if isinstance(listing, str) else None
                self._folder_state = {"folder": folder, "reason": reason}
                if reason:
                    listing = {}
                self._progress = {"done": 0, "total": len(listing)}
                stale = False
                for path, entry in listing.items():
                    fact = self._verify(path, entry)
                    if self._still_current(fact):
                        self._install(conn, fact, 2, _now())
                    else:
                        stale = True
                    del fact
                    self._progress["done"] += 1
                self._commit(conn, meta, build_state="complete", folder=folder,
                             listed_at=_now() if folder and not reason else "",
                             listing_signature=listing_signature(listing) if folder and not reason and not stale else "")
                self._status, self._reason = "ready", ""
                self._complete = True
                self._retry_unreadable = False
            except (sqlite3.DatabaseError, OSError) as exc:
                conn.rollback()
                self._failure(exc)
                return self._status
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()
            self._cleanup_asides(rebuild_reason or "rebuild completed")
        return self._status

    # @beacon[
    #   id=archive-catalog@cleanup-asides,
    #   role=ArchiveCatalog._cleanup_asides: completed-rebuild residue cleanup,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Under the existing writer lock, logs and removes only the completed rebuild's fixed runtime aside names and SQLite companions; a failure is reported and retried by open or the next ready pass, never a timer or archive-folder scrub.,
    # ]
    def _cleanup_asides(self, reason):
        """Resume the same owned cleanup under the caller's writer lock."""
        try:
            for name in ("archive_catalog.previous.sqlite3", "archive_catalog.damaged.sqlite3"):
                aside = self.path.with_name(name)
                for suffix in ("", "-wal", "-shm"):
                    part = Path(str(aside) + suffix)
                    if part.exists():
                        self._logger.warning("Removing rebuilt catalog aside %s (%s bytes): %s", part, part.stat().st_size, reason)
                        part.unlink(missing_ok=True)
            self._cleanup_pending = False
        except OSError as exc:
            self._cleanup_pending = True
            self._failure(exc)

    # @beacon[
    #   id=archive-catalog@install_written_file,
    #   role=ArchiveCatalog.install_written_file: export and mount install,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Installs an admitted daemon-written file from its verified document and read-back bytes without a parse or second listing; attempts lazy open without waiting on publication and defers building. One restatted install commits once; failure never changes the export acknowledgment.,
    # ]
    def install_written_file(self, path, document, data, stat=None):
        """Attempt lazy open, then install only if ready, without reparsing.

        Return None outside the folder, False for a deferred/failed attempt,
        and True after installation. Open never waits for a background build,
        including pre-publication. The caller owns the unchanged ack/log.
        """
        from .tool_path_resolution import resolve_tool_path

        folder = str(self.store._folder_provider() or "").strip()
        path = Path(path)
        if not folder or path.name.startswith(".") or path.suffix.lower() != ".json":
            return None
        resolved = resolve_tool_path(folder, param="archive_folder", context="archive folder", direction="read").resolved
        if path.resolve().parent != Path(resolved).resolve():
            return None
        if self._status == "building" and (self._opening or self._opened):
            self._request_build()
            return False
        if not self._opened:
            self.open()
        if self._status != "ready":
            self._request_build()
            return False
        try:
            stat = stat or path.stat()
            if len(data) != stat.st_size:
                return False
            fact = reduce_document(document, path=str(path), name=path.name, size=stat.st_size,
                                   mtime_ns=stat.st_mtime_ns, sha256=hashlib.sha256(data).hexdigest())
            with self._writer_lock:
                if not self._still_current(fact):
                    return False
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    meta = self._meta(conn)
                    if self._install(conn, fact, int(meta["generation"]) + 1, _now()):
                        # The next shared listing establishes a complete signature.
                        self._commit(conn, meta, listing_signature="")
                    else:
                        conn.rollback()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
            return True
        except (sqlite3.DatabaseError, OSError) as exc:
            self._failure(exc)
            self._request_build()
            return False

    # @beacon[
    #   id=archive-catalog@report_changed,
    #   role=ArchiveCatalog.report_changed: E6 provider,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Marks a reported location unreadable in one generation and queues its file for unconditional next-pass verification even when size and mtime are unchanged; core reservations survive.,
    # ]
    def report_changed(self, unit_key, file, byte_offset=0):
        """E6 provider; the loader, in U2, owns refusal of the loaded bytes."""
        if self._status != "ready":
            raise CatalogNotReady(self._status, self._reason)
        with self._writer_lock:
            try:
                conn = self._connect()
            except (sqlite3.DatabaseError, OSError) as exc:
                self._failure(exc)
                self._request_build()
                return False
            try:
                conn.execute("BEGIN IMMEDIATE")
                meta = self._meta(conn)
                uid = conn.execute("SELECT unit_id FROM unit WHERE unit_key=?", (unit_key,)).fetchone()
                if uid is None:
                    conn.rollback()
                    return False
                reason = "bytes changed since verification"
                result = conn.execute("UPDATE location SET state='unreadable', reason=? WHERE unit_id=? AND file=? AND byte_offset=?",
                                      (reason, uid[0], file, byte_offset))
                if not result.rowcount:
                    conn.rollback()
                    return False
                if not conn.execute("SELECT 1 FROM location WHERE file=? AND state='verified'", (file,)).fetchone():
                    conn.execute("UPDATE file SET state='unreadable', reason=? WHERE name=?", (reason, file))
                self._commit(conn, meta)
                self._queued[file] = object()
                return True
            except (sqlite3.DatabaseError, OSError) as exc:
                conn.rollback()
                self._failure(exc)
                self._request_build()
                return False
            finally:
                conn.close()

    # @beacon[
    #   id=archive-catalog@read-decision,
    #   role=ArchiveCatalog.read_decision: one generation per reader decision,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Pins a per-thread read-only WAL snapshot across S1-S8 calls without taking the writer lock; complete facts remain unavailable in generation 1 and nesting reuses the same decision.,
    # ]
    @contextmanager
    def read_decision(self):
        """Pin one committed generation across any number of S1-S8 calls."""
        nested = getattr(self._local, "decision", None)
        if nested is not None:
            yield nested
            return
        if self._status == "failed":
            raise CatalogFailed(self._reason)
        if not self._published:
            raise CatalogNotReady(self._status, self._reason)
        conn = None
        try:
            with self._connection_lock:
                if not self._published:
                    raise CatalogNotReady(self._status, self._reason)
                tid = threading.get_ident()
                conn = self._connections.get(tid)
                if conn is None:
                    conn = self._connect(readonly=True)
                    self._connections[tid] = conn
                conn.execute("BEGIN")
                read = CatalogRead(self, conn, self._meta(conn))
            self._local.decision = read
            yield read
        except sqlite3.DatabaseError as exc:
            self._failure(exc)
            self._request_build()
            raise CatalogNotReady(self._status, str(exc)) from exc
        finally:
            self._local.decision = None
            if conn is not None:
                with self._connection_lock:
                    if conn.in_transaction:
                        conn.rollback()

    def status(self):
        """S1 remains available even when no SQLite generation can open."""
        if not self._published or self._status == "failed":
            return {"catalog_id": None, "generation": None, "status": self._status,
                    "reason": self._reason, "schema_version": SCHEMA_VERSION,
                    "folder_state": dict(self._folder_state), "progress": dict(self._progress),
                    "last_write_failed": self._last_write_failed}
        try:
            with self.read_decision() as read:
                return read.status()
        except CatalogNotReady:
            return {"catalog_id": None, "generation": None, "status": self._status,
                    "reason": self._reason, "schema_version": SCHEMA_VERSION,
                    "folder_state": dict(self._folder_state), "progress": dict(self._progress),
                    "last_write_failed": self._last_write_failed}

    def by_id(self, record_id):
        with self.read_decision() as read:
            return read.by_id(record_id)

    def by_prefix(self, prefix, limit):
        with self.read_decision() as read:
            return read.by_prefix(prefix, limit)

    def by_core(self, core):
        with self.read_decision() as read:
            return read.by_core(core)

    def unit(self, unit_key):
        with self.read_decision() as read:
            return read.unit(unit_key)

    def read_plan(self, unit_key):
        with self.read_decision() as read:
            return read.read_plan(unit_key)

    def parts_of(self, logical_root_id):
        with self.read_decision() as read:
            return read.parts_of(logical_root_id)

    def inventory(self):
        with self.read_decision() as read:
            return read.inventory()


class CatalogRead:
    """S1-S8 and holder-source facts on one snapshot, without archive opens.

    Summaries decode only their own fields, not discarded full unit JSON.
    Holder explanations share location/file conversion, never S5 records.
    """

    def __init__(self, owner, conn, meta):
        self.owner, self.conn, self.meta = owner, conn, meta
        self.reason = owner._reason
        self.status_value = "ready" if meta["build_state"] == "complete" else "building"
        self.envelope = {"catalog_id": meta["catalog_id"], "generation": int(meta["generation"]),
                         "status": self.status_value}

    def _ready(self):
        if self.status_value != "ready":
            raise CatalogNotReady(self.status_value, "unit facts are unavailable until the build commits")

    def _answer(self, **values):
        return {**self.envelope, **values}

    def _locations(self, unit_id, *, with_file_rows=True):
        """One ordered location conversion; summaries need no file payloads."""
        locations = [dict(r) for r in self.conn.execute(
            "SELECT * FROM location WHERE unit_id=? ORDER BY file, byte_offset", (unit_id,))]
        for loc in locations:
            loc.pop("unit_id")
            if with_file_rows:
                loc["file_row"] = dict(self.conn.execute("SELECT * FROM file WHERE name=?", (loc["file"],)).fetchone())
        return locations

    def _placement(self, unit, locations):
        """Shared stored state and primary/effective-parent selection, no I/O."""
        primary = next((loc for loc in locations if loc["state"] == "verified"), None)
        return {
            "stored_state": "superseded" if unit["superseded_by"] else ("current" if primary else "unreadable"),
            "effective_parent": (primary["mount_parent_id"] if primary and primary["mount_parent_id"] else unit["source_parent_id"]),
            "primary_file": primary["file"] if primary else None,
        }

    def _unit(self, row):
        """Full S5 conversion, preserving all JSON and ordered file facts."""
        unit = dict(row)
        for key in ("root_ids", "ap_cores", "block", "superseded_by"):
            unit[key] = json.loads(unit[key]) if unit[key] else ([] if key == "superseded_by" else None)
        locations = self._locations(unit["unit_id"])
        unit.update(self._placement(unit, locations))
        unit["locations"] = locations
        unit.pop("unit_id")
        return unit

    # @beacon[
    #   id=archive-catalog@unit-summary,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Projects the existing unit summary without decoding discarded block/AP-core JSON or fetching unused file rows. Shares ordered location and placement conversion with S5 in the held generation; eager S4 facts and logical answers are unchanged.,
    # ]
    def _summary(self, row):
        """Convert only summary fields, not a full unit that is then discarded."""
        unit = {key: row[key] for key in (
            "unit_key", "structural_kind", "caller_label", "logical_root_id", "exported_at",
            "root_ids", "source_parent_id", "superseded_by")}
        for key in ("root_ids", "superseded_by"):
            unit[key] = json.loads(unit[key]) if unit[key] else ([] if key == "superseded_by" else None)
        unit.update(self._placement(unit, self._locations(row["unit_id"], with_file_rows=False)))
        return {key: unit[key] for key in (
            "unit_key", "stored_state", "structural_kind", "caller_label", "logical_root_id",
            "exported_at", "root_ids", "effective_parent", "primary_file")}

    def _rows(self, sql, params):
        """Preserve record order/shape while selecting only needed unit columns."""
        result = []
        for row in self.conn.execute(sql, params):
            record = dict(row)
            uid = record.pop("unit_id")
            record.pop("id_norm", None)
            record.pop("payload_ordinal", None)
            record["unit"] = self._summary(self.conn.execute(
                "SELECT unit_id, unit_key, structural_kind, caller_label, logical_root_id, "
                "exported_at, root_ids, source_parent_id, superseded_by FROM unit WHERE unit_id=?", (uid,)).fetchone())
            result.append(record)
        return result

    def status(self):
        counts = {}
        counts["files"] = dict(self.conn.execute("SELECT state, COUNT(*) FROM file GROUP BY state"))
        counts["units"] = dict(self.conn.execute("""SELECT CASE
            WHEN superseded_by IS NOT NULL AND superseded_by!='[]' THEN 'superseded'
            WHEN EXISTS (SELECT 1 FROM location l WHERE l.unit_id=u.unit_id AND l.state='verified') THEN 'current'
            ELSE 'unreadable' END, COUNT(*) FROM unit u GROUP BY 1"""))
        counts["records"] = self.conn.execute("SELECT COUNT(*) FROM record").fetchone()[0]
        counts["cores"] = self.conn.execute("SELECT COUNT(*) FROM core_memory").fetchone()[0]
        memory = {"memory_started_at": self.meta["memory_started_at"],
                  "memory_carried": self.meta["memory_carried"] == "1",
                  "gaps": [dict(row) for row in self.conn.execute("SELECT * FROM memory_gap ORDER BY file")]}
        memory["report"] = ("Core memory was carried forward." if memory["memory_carried"] else
                            "Cores carried only by files removed before this memory started cannot be known.")
        return self._answer(reason=self.reason, schema_version=int(self.meta["schema_version"]),
            committed_at=self.meta["committed_at"],
            listing={key: self.meta[key] for key in ("folder", "listed_at", "listing_signature")},
            counts=counts, memory=memory, folder_state=dict(self.owner._folder_state),
            progress=dict(self.owner._progress), last_write_failed=self.owner._last_write_failed)

    def by_id(self, record_id):
        self._ready()
        return self._answer(rows=self._rows("SELECT * FROM record WHERE id_norm=? ORDER BY unit_id", (_normalize_id(record_id),)))

    def by_prefix(self, prefix, limit):
        self._ready()
        prefix = _normalize_id(prefix)
        if not 1 <= len(prefix) <= 32 or any(c not in "0123456789abcdef" for c in prefix):
            raise ValueError("normalized prefix must have 1 to 32 hexadecimal characters")
        if not isinstance(limit, int) or limit < 0:
            raise ValueError("prefix limit must be a nonnegative integer")
        params = (prefix, prefix + "g")
        count = self.conn.execute("SELECT COUNT(*) FROM record WHERE id_norm>=? AND id_norm<?", params).fetchone()[0]
        return self._answer(rows=self._rows("SELECT * FROM record WHERE id_norm>=? AND id_norm<? ORDER BY id_norm, unit_id LIMIT ?", (*params, limit)), count=count)

    def by_core(self, core):
        memory = self.conn.execute("SELECT * FROM core_memory WHERE core=?", (core,)).fetchone()
        if self.status_value == "building":
            return self._answer(reserved=memory is not None, memory=dict(memory) if memory else None,
                                holders=None, holders_available=False)
        rows = self._rows("SELECT * FROM record WHERE core=? ORDER BY id_norm, unit_id", (core,))
        vaults = []
        for row in self.conn.execute("SELECT * FROM unit WHERE structural_kind='vault'"):
            if core in json.loads(row["ap_cores"]):
                vaults.append(self._summary(row))
        return self._answer(reserved=memory is not None, memory=dict(memory) if memory else None,
                            holders={"records": rows, "vaults": vaults}, holders_available=True)

    # @beacon[
    #   id=archive-catalog@holder-source,
    #   slice_labels=nexus--archives,
    #   kind=ast,
    #   comment=Projects one holder's existing file and location facts through shared ordered location conversion without full unit JSON. Verified-first then file/offset order or first-seen file fallback in the held generation; complete facts only with no S5 records or archive read.,
    # ]
    def holder_source(self, unit_key: str | None, *, first_seen_file: str | None = None) -> dict:
        """Explain a selected holder, not a read plan or proof of readability.

        File and location states remain distinct; full unit JSON is not decoded.
        A lost unit/location can
        explain only its first-seen file row, or no source when that is gone.
        """
        self._ready()
        row = self.conn.execute("SELECT unit_id FROM unit WHERE unit_key=?", (unit_key,)).fetchone() if unit_key else None
        locations = self._locations(row["unit_id"]) if row else []
        location = next((loc for loc in locations if loc["state"] == "verified"), None)
        if location is None and locations:
            location = locations[0]
        if location is not None:
            file = location["file_row"]
        else:
            file = self.conn.execute("SELECT * FROM file WHERE name=?", (first_seen_file,)).fetchone() if first_seen_file else None
        source = None if file is None else {
            "file": file["name"], "path": file["path"], "file_state": file["state"], "reason": file["reason"],
            "location_state": location["state"] if location else None,
            "location_reason": location["reason"] if location else None,
        }
        return self._answer(source=source)

    def unit(self, unit_key):
        self._ready()
        row = self.conn.execute("SELECT * FROM unit WHERE unit_key=?", (unit_key,)).fetchone()
        if row is None:
            return self._answer(unit=None)
        unit = self._unit(row)
        unit["records"] = [dict(r) for r in self.conn.execute(
            "SELECT id, parent, core, name FROM record WHERE unit_id=? ORDER BY payload_ordinal", (row["unit_id"],))]
        return self._answer(unit=unit)

    def read_plan(self, unit_key):
        self._ready()
        row = self.conn.execute("SELECT * FROM unit WHERE unit_key=?", (unit_key,)).fetchone()
        locations = self._unit(row)["locations"] if row else []
        primary = next((loc for loc in locations if loc["state"] == "verified"), None)
        if primary is None:
            return self._answer(plan=None, state="unreadable", reasons=[loc["reason"] for loc in locations])
        plan = {key: primary[key] for key in ("file", "container", "byte_offset", "byte_length", "bytes_sha256")}
        plan.update({key: primary["file_row"][key] for key in ("path", "size", "mtime_ns")})
        return self._answer(plan=plan, state="verified")

    def parts_of(self, logical_root_id):
        self._ready()
        return self._answer(units=[{**self._summary(row), "part_order": row["part_order"]}
            for row in self.conn.execute("SELECT * FROM unit WHERE logical_root_id=? ORDER BY part_order, unit_key", (logical_root_id,))])

    def inventory(self):
        self._ready()
        units = []
        for row in self.conn.execute("SELECT * FROM unit ORDER BY unit_key"):
            unit = self._unit(row)
            units.append({**self._summary(row), "record_count": unit["record_count"],
                          "ap_core_count": len(unit["ap_cores"]), "source_priority": unit["source_priority"],
                          "locations": unit["locations"]})
        files = [dict(row) for row in self.conn.execute("SELECT * FROM file ORDER BY name")]
        for file in files:
            if file["state"] == "missing":
                cores = {row[0] for row in self.conn.execute("SELECT core FROM core_memory WHERE first_seen_file=?", (file["name"],))}
                for row in self.conn.execute("SELECT ap_cores FROM unit JOIN location USING (unit_id) WHERE file=?", (file["name"],)):
                    cores.update(json.loads(row[0]))
                file["reserved_core_count"] = len(cores)
        return self._answer(files=files, units=units)
