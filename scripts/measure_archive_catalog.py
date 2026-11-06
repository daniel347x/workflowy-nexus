#!/usr/bin/env python3
"""Measure W1-U1's archive catalog on copies of v1 archive files.

Usage::

    python scripts/measure_archive_catalog.py <copies folder> <output folder>

What it measures (W1-U1 §9, "The measurement, on copies"; C-1 K1):

* it lists the supplied folder through ``ArchiveStore``'s one lister and
  verifies every file through ``ArchiveStore._parse_file`` -- the same code
  the catalog build uses; it adds no second lister, parser or reader;
* every copy's name, size, ``mtime_ns`` and SHA-256 are recorded before and
  after the measurement, and a changed byte fails the run;
* a fresh catalog's open and its synchronous build-worker invocation are
  timed, then a schema-forced rebuild, then a cold open of the finished
  catalog;
* each file's parse peak RSS is measured in an isolated child interpreter so
  that the peak is not cumulative across files;
* exact, prefix and core lookups are timed inside one ``read_decision``;
* the fresh core memory is compared with today's
  ``ArchiveStore.all_ap_cores()`` on the same copies (C-1 K1);
* W1-U1 §6.10's year (5,000,000,000 bytes, 400,000 record rows, 200,000
  distinct cores, 100 v1 files) is projected from the measured rates.

Isolation.  Before importing ``workflowy_mcp`` the script points
``WORKFLOWY_MCP_TEST_RUNTIME_DIR`` at ``<output>/runtime`` and
``TMPDIR``/``TEMP``/``TMP`` at a fresh directory under
``/tmp/opencode/unified-archiving-u1`` (``C:/tmp/unified-archiving/u1`` on
Windows), and ``PYTHONPYCACHEPREFIX`` at that same scratch directory.  It
never writes an archive file, production configuration or the production
runtime folder.  It refuses to run when the ``workflowy_mcp`` package imports
from outside this checkout: no ``sys.path`` editing is performed, so the
caller's interpreter must already load this worktree (its venv, or
``PYTHONPATH=<worktree>/src``).

Outputs, under the output folder: ``archive_catalog.sqlite3`` (with its WAL)
and ``measurement.json`` -- the receipt.  Exit 0 on success, 2 on an
environment or usage failure, 3 when a measurement assertion fails (the
receipt is still written), and 1 on an unexpected failure.
"""

from __future__ import annotations

import argparse
import hashlib
import gc
import json
import os
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

try:  # POSIX; Windows uses psapi in the isolated child instead.
    import resource
except ImportError:  # pragma: no cover - Windows interpreter
    resource = None

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parents[1]
TMP_ROOT_POSIX = Path("/tmp/opencode/unified-archiving-u1")
TMP_ROOT_WINDOWS = Path("C:/tmp/unified-archiving/u1")

# W1-U1 §6.10's illustrative year.  These are the projection's parameters,
# never a description of the measured folder.
TARGET = {
    "bytes": 5_000_000_000,
    "records": 400_000,
    "cores": 200_000,
    "files": 100,
}

LOOKUP_REPEATS = 200
EXIT_ENV = 2
EXIT_VERIFY = 3

PROOF_MODULES = (
    "workflowy_mcp",
    "workflowy_mcp.archive_store",
    "workflowy_mcp.archive_catalog",
    "workflowy_mcp.node_archive",
    "workflowy_mcp.config",
)


class EnvironmentProblem(RuntimeError):
    """The script cannot run in this interpreter, folder or checkout (exit 2)."""


class MeasurementFailure(RuntimeError):
    """A measured step did not complete as the specification requires."""


# ---------------------------------------------------------------------------
# Small shared shapes
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_from_ns(value: int) -> str:
    return datetime.fromtimestamp(value / 1_000_000_000, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )


def _sha256_file(path: "str | os.PathLike[str]") -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_lines(values) -> str:
    return hashlib.sha256("\n".join(values).encode("utf-8")).hexdigest()


def _write_json(path: "str | os.PathLike[str]", payload) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    temporary.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _is_within(child: "str | os.PathLike[str]", parent: "str | os.PathLike[str]") -> bool:
    try:
        child_path = Path(child).resolve()
        parent_path = Path(parent).resolve()
    except (OSError, RuntimeError):
        return False
    return child_path == parent_path or parent_path in child_path.parents


def _host_family() -> str:
    if os.name == "nt":
        return "windows"
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower()
    except OSError:
        release = ""
    if "microsoft" in release:
        return "wsl"
    return "linux"


def _tmp_root() -> Path:
    return TMP_ROOT_WINDOWS if os.name == "nt" else TMP_ROOT_POSIX


def _pick_tmp_base() -> Path:
    root = _tmp_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EnvironmentProblem(
            f"the allowed scratch root {root} cannot be created: {exc}"
        ) from exc
    for key in ("TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(key)
        if value and _is_within(Path(value).expanduser(), root):
            return Path(value).expanduser().resolve()
    return root.resolve()


def _isolate(runtime_dir: Path, scratch_dir: Path) -> None:
    """Pin the test runtime and all temporary/bytecode output to its roots."""
    runtime_dir = Path(runtime_dir).resolve()
    scratch_dir = Path(scratch_dir).resolve()
    runtime_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)
    for key in ("TMPDIR", "TEMP", "TMP"):
        os.environ[key] = str(scratch_dir)
    os.environ["WORKFLOWY_MCP_TEST_RUNTIME_DIR"] = str(runtime_dir)
    pycache = str(scratch_dir / "pycache")
    os.environ["PYTHONPYCACHEPREFIX"] = pycache
    sys.pycache_prefix = pycache
    import tempfile

    tempfile.tempdir = str(scratch_dir)


def _prepare_run_dirs(copies: Path, output: Path) -> "tuple[Path, Path]":
    if not copies.is_dir():
        raise EnvironmentProblem(f"the copies folder is not a directory: {copies}")
    if _is_within(output, copies):
        raise EnvironmentProblem(
            "the output folder is inside the copies folder; the measurement must "
            "not add files to the archive folder it reads"
        )
    try:
        output.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EnvironmentProblem(f"the output folder cannot be created: {exc}") from exc
    base = _pick_tmp_base()
    scratch = base / f"measure-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        scratch.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise EnvironmentProblem(f"the scratch directory cannot be created: {exc}") from exc
    runtime = output / "runtime"
    _isolate(runtime, scratch)
    return scratch, runtime


def _timed(callable_):
    started = time.perf_counter_ns()
    result = callable_()
    return (time.perf_counter_ns() - started) / 1_000_000_000.0, result


def _stats_ns(samples) -> dict:
    if not samples:
        return {"count": 0}
    ordered = sorted(int(value) for value in samples)
    micros = [value / 1000.0 for value in ordered]
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * 0.95)))
    return {
        "count": len(ordered),
        "min_us": round(micros[0], 3),
        "median_us": round(statistics.median(micros), 3),
        "mean_us": round(statistics.fmean(micros), 3),
        "p95_us": round(micros[index], 3),
        "max_us": round(micros[-1], 3),
        "total_us": round(sum(micros), 3),
    }


def _timed_calls(callable_, repeats: int) -> "tuple[dict, object]":
    callable_()  # warm the statement cache; also surfaces a broken call early
    samples = []
    answer = None
    for _ in range(repeats):
        started = time.perf_counter_ns()
        answer = callable_()
        samples.append(time.perf_counter_ns() - started)
    return _stats_ns(samples), answer


# ---------------------------------------------------------------------------
# Catalog file family and storage facts
# ---------------------------------------------------------------------------


def _catalog_variants(path: Path) -> "list[Path]":
    path = Path(path)
    bases = [path]
    for name in ("previous", "damaged"):
        bases.append(path.with_name(f"{path.stem}.{name}{path.suffix}"))
    variants = []
    for base in bases:
        for suffix in ("", "-wal", "-shm", "-journal"):
            variants.append(Path(str(base) + suffix))
    return variants


def _remove_catalog_family(path: Path) -> "list[str]":
    removed = []
    for candidate in _catalog_variants(Path(path)):
        try:
            if candidate.exists():
                candidate.unlink()
                removed.append(candidate.name)
        except OSError as exc:
            removed.append(f"{candidate.name} (could not remove: {exc})")
    return removed


def _file_sizes(path: Path) -> dict:
    path = Path(path)

    def size(part: Path) -> int:
        try:
            return part.stat().st_size if part.exists() else 0
        except OSError:
            return 0

    main = size(path)
    wal = size(Path(str(path) + "-wal"))
    shm = size(Path(str(path) + "-shm"))
    journal = size(Path(str(path) + "-journal"))
    return {
        "main_bytes": main,
        "wal_bytes": wal,
        "shm_bytes": shm,
        "journal_bytes": journal,
        "total_bytes": main + wal + shm + journal,
    }


def _group_dbstat(rows) -> dict:
    groups = {
        "record": 0,
        "core_memory": 0,
        "unit": 0,
        "location": 0,
        "file": 0,
        "meta": 0,
        "other": 0,
    }
    for row in rows:
        name = str(row["name"])
        low = name.lower()
        size = int(row["bytes"] or 0)
        if (
            low == "record"
            or low.startswith("record_by_")
            or low.startswith("sqlite_autoindex_record")
        ):
            groups["record"] += size
        elif low.startswith("core_memory"):
            groups["core_memory"] += size
        elif (
            low == "unit"
            or low.startswith("unit_by_")
            or low.startswith("sqlite_autoindex_unit")
        ):
            groups["unit"] += size
        elif low == "location" or low.startswith("location_by_") or low.startswith(
            "sqlite_autoindex_location"
        ):
            groups["location"] += size
        elif low == "file":
            groups["file"] += size
        elif low == "meta":
            groups["meta"] += size
        else:
            groups["other"] += size
    return groups


def _measure_catalog_storage(path: Path) -> dict:
    """Checkpoint and read sizes/pragmas/dbstat for a closed catalog."""
    info: dict = {"path": str(path), "dbstat_error": None}
    try:
        connection = sqlite3.connect(str(path))
    except sqlite3.DatabaseError as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        info.update(_file_sizes(path))
        return info
    try:
        try:
            info["checkpoint"] = list(
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() or ()
            )
        except sqlite3.DatabaseError as exc:
            info["checkpoint_error"] = str(exc)
        for pragma in ("page_size", "page_count", "freelist_count", "journal_mode"):
            try:
                info[f"pragma_{pragma}"] = connection.execute(
                    f"PRAGMA {pragma}"
                ).fetchone()[0]
            except sqlite3.DatabaseError as exc:
                info[f"pragma_{pragma}_error"] = str(exc)
        try:
            rows = [
                {"name": row[0], "bytes": row[1]}
                for row in connection.execute(
                    "SELECT name, SUM(pgsize) FROM dbstat GROUP BY name ORDER BY 2 DESC"
                )
            ]
            info["dbstat"] = rows
            info["dbstat_groups"] = _group_dbstat(rows)
        except sqlite3.DatabaseError as exc:
            info["dbstat_error"] = str(exc)
    finally:
        connection.close()
    info.update(_file_sizes(path))
    return info


# ---------------------------------------------------------------------------
# Manifests and catalog/manifest cross-check
# ---------------------------------------------------------------------------


def _manifest(store, folder: Path) -> "list[dict]":
    listing = store._list_folder(str(folder))
    if isinstance(listing, str):
        raise MeasurementFailure(f"the copies folder cannot be listed: {listing}")
    rows = []
    for path, (name, mtime_ns, size) in sorted(
        listing.items(), key=lambda pair: pair[1][0].lower()
    ):
        stat = os.stat(path)
        rows.append(
            {
                "name": name,
                "path": str(path),
                "size": size,
                "mtime_ns": mtime_ns,
                "mtime_utc": _iso_from_ns(mtime_ns),
                "sha256": _sha256_file(path),
                "stat_size": stat.st_size,
                "stat_mtime_ns": stat.st_mtime_ns,
                "listing_matches_read_stat": (stat.st_size, stat.st_mtime_ns)
                == (size, mtime_ns),
            }
        )
    return rows


def _manifest_summary(rows) -> dict:
    sizes = [row["size"] for row in rows]
    largest = max(rows, key=lambda row: row["size"]) if rows else None
    return {
        "file_count": len(rows),
        "total_bytes": sum(sizes),
        "largest_file": largest["name"] if largest else None,
        "largest_bytes": max(sizes) if sizes else 0,
    }


def _compare_manifests(before, after) -> dict:
    before_by = {row["name"]: row for row in before}
    after_by = {row["name"]: row for row in after}
    changed = []
    for name in sorted(set(before_by) | set(after_by)):
        old = before_by.get(name)
        new = after_by.get(name)
        if old is None or new is None:
            changed.append(
                {"name": name, "problem": "appeared" if old is None else "vanished"}
            )
            continue
        differences = {
            key: [old[key], new[key]]
            for key in ("size", "mtime_ns", "sha256")
            if old[key] != new[key]
        }
        if differences:
            changed.append({"name": name, "differences": differences})
    return {
        "unchanged": not changed,
        "before_count": len(before_by),
        "after_count": len(after_by),
        "changed": changed,
    }


def _inventory_summary(inventory) -> dict:
    files = [
        {
            "name": row.get("name"),
            "state": row.get("state"),
            "size": row.get("size"),
            "mtime_ns": row.get("mtime_ns"),
            "sha256": row.get("sha256"),
            "reason": row.get("reason"),
            "verified_at": row.get("verified_at"),
        }
        for row in inventory.get("files", [])
    ]
    units = [
        {
            "unit_key": unit.get("unit_key"),
            "structural_kind": unit.get("structural_kind"),
            "primary_file": unit.get("primary_file"),
            "record_count": unit.get("record_count"),
            "ap_core_count": unit.get("ap_core_count"),
            "source_priority": unit.get("source_priority"),
            "exported_at": unit.get("exported_at"),
            "stored_state": unit.get("stored_state"),
            "location_count": len(unit.get("locations", [])),
        }
        for unit in inventory.get("units", [])
    ]
    kinds: dict = {}
    for unit in units:
        kinds[unit["structural_kind"]] = kinds.get(unit["structural_kind"], 0) + 1
    return {
        "file_count": len(files),
        "unit_count": len(units),
        "record_count_sum": sum(unit.get("record_count") or 0 for unit in units),
        "core_count_sum": sum(unit.get("ap_core_count") or 0 for unit in units),
        "kinds": kinds,
        "files": files,
        "units": units,
    }


def _catalog_manifest_check(before, inventory) -> dict:
    file_rows = {row.get("name"): row for row in inventory.get("files", [])}
    unit_by_file: "dict[str, list[dict]]" = {}
    unit_record_counts = {}
    for unit in inventory.get("units", []):
        for location in unit.get("locations", []):
            if location.get("state") == "verified":
                unit_by_file.setdefault(location.get("file"), []).append(unit)
                unit_record_counts[location.get("file")] = unit.get("record_count")
    mismatches = []
    one_unit_per_file = True
    for row in before:
        name = row["name"]
        stored = file_rows.get(name)
        if stored is None:
            mismatches.append({"name": name, "problem": "not in the catalog"})
            continue
        for key in ("size", "mtime_ns", "sha256"):
            if stored.get(key) != row.get(key):
                mismatches.append(
                    {
                        "name": name,
                        "field": key,
                        "catalog": stored.get(key),
                        "manifest": row.get(key),
                    }
                )
        units = unit_by_file.get(name, [])
        if len(units) != 1:
            one_unit_per_file = False
            mismatches.append(
                {"name": name, "problem": f"{len(units)} verified units for one v1 file"}
            )
    for name in sorted(set(file_rows) - {row["name"] for row in before}):
        mismatches.append(
            {"name": name, "problem": "catalog has a file the listing did not"}
        )
    return {
        "files_checked": len(before),
        "one_unit_per_file": one_unit_per_file,
        "unit_record_counts": unit_record_counts,
        "mismatches": mismatches,
    }


# ---------------------------------------------------------------------------
# The measured catalog
# ---------------------------------------------------------------------------


def _measure_lookups(catalog) -> dict:
    result = {"repeats": LOOKUP_REPEATS, "generation": None}
    with catalog.read_decision() as read:
        result["generation"] = read.envelope.get("generation")
        started = time.perf_counter_ns()
        inventory = read.inventory()
        result["inventory_seconds"] = (time.perf_counter_ns() - started) / 1_000_000_000.0
        result["inventory"] = {
            "file_count": len(inventory.get("files", [])),
            "unit_count": len(inventory.get("units", [])),
        }

        sample_record_id = None
        sample_record_norm = None
        sample_core = None
        sample_unit_key = None
        for unit in inventory.get("units", []):
            if sample_unit_key is None:
                sample_unit_key = unit.get("unit_key")
            payload = read.unit(unit.get("unit_key")).get("unit")
            if not payload:
                continue
            for record in payload.get("records", []):
                raw_id = str(record.get("id") or "")
                normalized = raw_id.replace("-", "").lower()
                if (
                    sample_record_id is None
                    and len(normalized) >= 8
                    and all(char in "0123456789abcdef" for char in normalized)
                ):
                    sample_record_id = raw_id
                    sample_record_norm = normalized
                if sample_core is None and record.get("core"):
                    sample_core = record.get("core")
            if sample_record_id and sample_core:
                break
        if sample_core is None:
            row = read.conn.execute(
                "SELECT core FROM core_memory ORDER BY core LIMIT 1"
            ).fetchone()
            sample_core = row[0] if row else None
        if sample_record_id is None:
            raise MeasurementFailure(
                "the fresh catalog has no hexadecimal record id to time an exact lookup"
            )
        if sample_core is None:
            raise MeasurementFailure("the fresh catalog has no core to time a core lookup")
        prefix = sample_record_norm[:8]
        result["samples"] = {
            "record_id": sample_record_id,
            "prefix": prefix,
            "core": sample_core,
            "unit_key": sample_unit_key,
        }

        stats, answer = _timed_calls(
            lambda: read.by_id(sample_record_id), LOOKUP_REPEATS
        )
        result["by_id"] = {
            "stats": stats,
            "rows": len(answer.get("rows", [])),
            "correct": bool(answer.get("rows")) and answer.get("generation") is not None,
        }

        stats, answer = _timed_calls(
            lambda: read.by_prefix(prefix, 10), LOOKUP_REPEATS
        )
        result["by_prefix"] = {
            "stats": stats,
            "reported_count": answer.get("count"),
            "rows": len(answer.get("rows", [])),
            "correct": (answer.get("count") or 0) > 0 and bool(answer.get("rows")),
        }

        stats, answer = _timed_calls(lambda: read.by_core(sample_core), LOOKUP_REPEATS)
        holders = answer.get("holders") or {}
        result["by_core"] = {
            "stats": stats,
            "reserved": answer.get("reserved"),
            "holders_available": answer.get("holders_available"),
            "holders_records": len(holders.get("records", [])),
            "holders_vaults": len(holders.get("vaults", [])),
            "correct": answer.get("reserved") is True,
        }

        # An absent core is only meaningful when the memory truly lacks it.
        absent = "ZZZZZZ"
        present = read.conn.execute(
            "SELECT 1 FROM core_memory WHERE core=?", (absent,)
        ).fetchone()
        if present is None:
            answer = read.by_core(absent)
            result["by_core_absent"] = {
                "core": absent,
                "reserved": answer.get("reserved"),
                "holders_available": answer.get("holders_available"),
                "correct": answer.get("reserved") is False,
            }

        if sample_unit_key:
            started = time.perf_counter_ns()
            answer = read.unit(sample_unit_key)
            result["by_unit"] = {
                "seconds": (time.perf_counter_ns() - started) / 1_000_000_000.0,
                "records": len((answer.get("unit") or {}).get("records", [])),
                "correct": answer.get("unit") is not None,
            }

        started = time.perf_counter_ns()
        read.status()
        result["status_seconds"] = (time.perf_counter_ns() - started) / 1_000_000_000.0
    return result


def _make_k1_store(copies: Path, catalog_path: Path):
    from workflowy_mcp.archive_store import ArchiveStore

    return ArchiveStore(
        folder_provider=lambda: str(copies), catalog_path=catalog_path
    )


def _k1(catalog, copies: Path, runtime: Path) -> "tuple[dict, list[str]]":
    """C-1 K1: the fresh catalog's memory equals today's ``all_ap_cores()``."""
    with catalog.read_decision() as read:
        catalog_cores = sorted(
            row[0] for row in read.conn.execute("SELECT core FROM core_memory")
        )
        generation = read.envelope.get("generation")

    k1_path = runtime / "k1_catalog.sqlite3"
    _remove_catalog_family(k1_path)
    k1_store = _make_k1_store(copies, k1_path)
    seconds, mapping = _timed(lambda: dict(k1_store.all_ap_cores()))
    today_cores = sorted(mapping)
    try:
        k1_store.catalog.close()
    except Exception:  # pragma: no cover - best-effort cleanup
        pass
    removed = _remove_catalog_family(k1_path)

    catalog_set = set(catalog_cores)
    today_set = set(today_cores)
    missing = sorted(today_set - catalog_set)
    extra = sorted(catalog_set - today_set)
    result = {
        "generation": generation,
        "catalog_count": len(catalog_cores),
        "today_count": len(today_cores),
        "equal": catalog_cores == today_cores,
        "missing_from_catalog_count": len(missing),
        "extra_in_catalog_count": len(extra),
        "missing_from_catalog_sample": missing[:20],
        "extra_in_catalog_sample": extra[:20],
        "catalog_cores_sha256": _sha256_lines(catalog_cores),
        "today_cores_sha256": _sha256_lines(today_cores),
        "today_all_ap_cores_seconds": seconds,
        "k1_catalog_removed": removed,
        "basis": (
            "today's resident-corpus all_ap_cores() in this same worktree; its "
            "ensure_loaded() also feeds the new catalog, which is removed again"
        ),
    }
    return result, catalog_cores


def _forge_schema_version(path: Path, value: str) -> None:
    connection = sqlite3.connect(str(path))
    try:
        updated = connection.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'", (value,)
        ).rowcount
        if updated != 1:
            raise MeasurementFailure(
                f"could not forge schema_version in {path}: {updated} meta rows updated"
            )
        connection.commit()
        try:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError:
            pass
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Isolated per-file peak RSS
# ---------------------------------------------------------------------------


def _peak_rss_bytes() -> "tuple[int | None, str]":
    # Linux getrusage can carry the pre-exec parent's high-water RSS into a
    # child. VmHWM belongs to this exec's address space, so the large K1
    # resident-store comparison in the parent cannot flatten every file peak.
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024, "proc-self-status VmHWM kib->bytes"
        except (OSError, ValueError):
            pass
    if resource is not None:
        raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":  # macOS reports bytes
            return int(raw), "bytes"
        return int(raw) * 1024, "kib->bytes"
    if os.name == "nt":  # pragma: no cover - Windows lane
        try:
            import ctypes
            from ctypes import wintypes

            class ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(ProcessMemoryCounters)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            if psapi.GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
            ):
                return int(counters.PeakWorkingSetSize), "peak_working_set"
        except Exception:
            pass
        return None, "unavailable"
    return None, "unavailable"  # pragma: no cover


# @beacon[
#   id=archive-catalog@peak-rss-child,
#   role=_peak_child_main: isolated per-file memory measurement,
#   slice_labels=nexus--archives,
#   kind=ast,
#   comment=Isolated one-file worker: in a fresh interpreter it constructs one ArchiveStore, times exactly one ArchiveStore._parse_file call on one copy, and reports the peak RSS above its post-import baseline so per-file peaks are never cumulative.,
# ]
def _peak_child_main(args) -> int:
    result_path = Path(args.peak_rss_result)
    payload: dict = {"ok": False, "error": None}
    try:
        runtime = Path(args.child_runtime).resolve()
        scratch = Path(args.child_tmp).resolve()
        if not _is_within(scratch, _tmp_root()):
            raise EnvironmentProblem(
                f"child scratch {scratch} is outside the allowed root {_tmp_root()}"
            )
        _isolate(runtime, scratch)
        from workflowy_mcp.archive_store import ArchiveStore

        path = Path(args.peak_rss_child).resolve()
        stat = path.stat()
        store = ArchiveStore(
            folder_provider=lambda: args.child_folder or str(path.parent),
            catalog_path=scratch / "peak-rss-catalog.sqlite3",
        )
        baseline, unit = _peak_rss_bytes()
        seconds, parsed = _timed(
            lambda: store._parse_file(
                str(path), path.name, stat.st_mtime_ns, stat.st_size
            )
        )
        peak, unit_after = _peak_rss_bytes()
        fact = parsed.get("_catalog_fact") or {}
        payload = {
            "ok": True,
            "name": path.name,
            "path": str(path),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "sha256": fact.get("sha256"),
            "verified": fact.get("state") == "verified",
            "reason": fact.get("reason") or parsed.get("reason") or "",
            "record_count": fact.get("record_count"),
            "unit_key": fact.get("unit_key"),
            "ap_core_count": len(fact.get("ap_cores") or []),
            "seconds": seconds,
            "baseline_peak_bytes": baseline,
            "peak_bytes": peak,
            "delta_bytes": (
                max(0, peak - baseline)
                if peak is not None and baseline is not None
                else None
            ),
            "peak_rss_basis": unit if unit == unit_after else f"{unit}/{unit_after}",
            "interpreter": sys.executable,
            "archive_store_module": str(
                Path(sys.modules["workflowy_mcp.archive_store"].__file__).resolve()
            ),
        }
    except Exception as exc:  # noqa: BLE001 - the child reports its own failure
        payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }
    _write_json(result_path, payload)
    return 0 if payload.get("ok") else 1


def _spawn_peak_child(
    copies: Path, output: Path, scratch: Path, row: dict, index: int
) -> dict:
    """Spawn one fresh interpreter for one file and collect its peak."""
    result_path = scratch / f"peak-{index:03d}.json"
    command = [
        sys.executable,
        str(SCRIPT_PATH),
        "--peak-rss-child",
        str(Path(row["path"])),
        "--peak-rss-result",
        str(result_path),
        "--child-runtime",
        str(Path(output) / "runtime"),
        "--child-tmp",
        str(scratch),
        "--child-folder",
        str(Path(copies)),
    ]
    environment = os.environ.copy()
    environment["WORKFLOWY_MCP_TEST_RUNTIME_DIR"] = str(Path(output) / "runtime")
    for key in ("TMPDIR", "TEMP", "TMP"):
        environment[key] = str(scratch)
    environment["PYTHONPYCACHEPREFIX"] = str(scratch / "pycache")
    try:
        completed = subprocess.run(
            [str(item) for item in command],
            cwd=str(REPO_ROOT),
            env=environment,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        return {
            "ok": False,
            "manifest_name": row["name"],
            "error": f"could not start the peak-RSS child: {exc}",
        }
    child = None
    if result_path.exists():
        try:
            child = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            child = {
                "ok": False,
                "error": f"child result unreadable: {type(exc).__name__}: {exc}",
            }
    if child is None:
        child = {"ok": False, "error": "the child produced no result file"}
    child["returncode"] = completed.returncode
    child["manifest_name"] = row["name"]
    child["manifest_size"] = row["size"]
    child["manifest_mtime_ns"] = row["mtime_ns"]
    child["manifest_sha256"] = row["sha256"]
    child["matches_manifest"] = (
        child.get("size") == row["size"]
        and child.get("mtime_ns") == row["mtime_ns"]
        and child.get("sha256") == row["sha256"]
    )
    if completed.returncode != 0 and not child.get("ok"):
        child["stderr"] = (completed.stderr or "")[-4000:]
        child["stdout"] = (completed.stdout or "")[-2000:]
    return child


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def _projection(receipt: dict) -> dict:
    inputs = receipt.get("inputs", {})
    manifest = inputs.get("before", [])
    status = receipt.get("catalog", {}).get("status") or {}
    counts = status.get("counts", {})
    total_files = len(manifest)
    total_bytes = sum(row["size"] for row in manifest)
    total_records = int(counts.get("records") or 0)
    total_cores = int(counts.get("cores") or 0)

    per_file = receipt.get("per_file", [])
    verified = [row for row in per_file if row.get("ok") and row.get("verified")]
    parse_seconds = sum(float(row.get("seconds") or 0) for row in verified)
    verified_bytes = sum(int(row.get("size") or 0) for row in verified)
    build_seconds = float(receipt.get("timings", {}).get("fresh_build_seconds") or 0)

    parse_bytes_per_second = (
        verified_bytes / parse_seconds if parse_seconds > 0 and verified_bytes else None
    )
    install_seconds = float(receipt.get("timings", {}).get("fresh_install_seconds") or 0)
    build_verify_seconds = float(receipt.get("timings", {}).get("fresh_verify_seconds") or 0)
    install_records_per_second = (
        total_records / install_seconds
        if install_seconds > 0 and total_records
        else None
    )

    projected_parse_seconds = (
        TARGET["bytes"] / parse_bytes_per_second
        if parse_bytes_per_second
        else None
    )
    projected_install_seconds = (
        TARGET["records"] / install_records_per_second
        if install_records_per_second
        else None
    )
    whole_build_scaled_seconds = (
        build_seconds * (TARGET["records"] / total_records)
        if build_seconds and total_records
        else None
    )
    projected_build_seconds = (
        build_verify_seconds * TARGET["bytes"] / total_bytes + (projected_install_seconds or 0.0)
        if total_bytes and build_verify_seconds else None
    )

    average_projected_file_bytes = TARGET["bytes"] / TARGET["files"]
    projected_incremental_parse_seconds = (
        average_projected_file_bytes / parse_bytes_per_second
        if parse_bytes_per_second
        else None
    )

    storage = receipt.get("catalog", {}).get("size") or {}
    dbstat_groups = storage.get("dbstat_groups") or {}
    catalog_bytes = int(
        (receipt.get("catalog", {}).get("size") or {}).get("total_bytes") or 0
    )
    if dbstat_groups and total_records:
        per_record = (dbstat_groups.get("record", 0) or 0) / total_records
        per_core = (
            (dbstat_groups.get("core_memory", 0) or 0) / total_cores
            if total_cores
            else 0.0
        )
        file_related = sum(
            (dbstat_groups.get(name, 0) or 0)
            for name in ("unit", "location", "file")
        )
        per_file_storage = file_related / total_files if total_files else 0.0
        base = (dbstat_groups.get("meta", 0) or 0) + (
            dbstat_groups.get("other", 0) or 0
        )
        projected_catalog_bytes = (
            base
            + per_record * TARGET["records"]
            + per_core * TARGET["cores"]
            + per_file_storage * TARGET["files"]
        )
        size_method = "dbstat per-table bytes divided by the measured row counts"
        size_terms = {
            "per_record_bytes": round(per_record, 3),
            "per_core_bytes": round(per_core, 3),
            "per_file_bytes": round(per_file_storage, 3),
            "base_bytes": base,
        }
    else:
        projected_catalog_bytes = (
            catalog_bytes * (TARGET["records"] / total_records)
            if catalog_bytes and total_records
            else None
        )
        size_method = (
            "total catalog bytes scaled by the record-count ratio (dbstat unavailable)"
        )
        size_terms = None

    rss_pairs = [
        (int(row.get("size") or 0), int(row.get("delta_bytes") or 0))
        for row in verified
        if row.get("delta_bytes") is not None and int(row.get("delta_bytes") or 0) > 0
    ]
    rss_slope = None
    if rss_pairs:
        numerator = sum(byte_size * delta for byte_size, delta in rss_pairs)
        denominator = sum(byte_size * byte_size for byte_size, _delta in rss_pairs)
        rss_slope = numerator / denominator if denominator else None
    largest_input_bytes = max((row["size"] for row in manifest), default=0)
    projected_peak = None
    if rss_slope is not None:
        projected_peak = {
            "average_file_bytes": int(rss_slope * average_projected_file_bytes),
            "largest_measured_file_bytes": int(rss_slope * largest_input_bytes),
        }

    return {
        "target": dict(TARGET),
        "measured": {
            "files": total_files,
            "bytes": total_bytes,
            "record_rows": total_records,
            "distinct_cores": total_cores,
            "verified_files": len(verified),
            "verified_bytes": verified_bytes,
            "parse_seconds_total": round(parse_seconds, 6),
            "build_seconds": round(build_seconds, 6),
            "install_seconds_estimate": round(install_seconds, 6),
            "parse_bytes_per_second": (
                round(parse_bytes_per_second, 3) if parse_bytes_per_second else None
            ),
            "install_records_per_second": (
                round(install_records_per_second, 3)
                if install_records_per_second
                else None
            ),
            "catalog_total_bytes": catalog_bytes,
        },
        "build": {
            "projected_parse_seconds": (
                round(projected_parse_seconds, 3)
                if projected_parse_seconds
                else None
            ),
            "projected_install_seconds": (
                round(projected_install_seconds, 3)
                if projected_install_seconds
                else None
            ),
            "projected_whole_build_seconds": (
                round(projected_build_seconds, 3) if projected_build_seconds else None
            ),
            "whole_build_scaled_by_records_seconds": (
                round(whole_build_scaled_seconds, 3)
                if whole_build_scaled_seconds
                else None
            ),
            "projected_incremental_one_average_file_seconds": (
                round(projected_incremental_parse_seconds, 3)
                if projected_incremental_parse_seconds
                else None
            ),
            "method": (
                "same-build verification time scaled by input bytes plus measured "
                "install time scaled by record rows; separate warm per-file parse "
                "rate and whole-build record scaling are cross-checks, not averaged estimates"
            ),
        },
        "catalog_size": {
            "projected_bytes": (
                int(projected_catalog_bytes)
                if projected_catalog_bytes is not None
                else None
            ),
            "projected_megabytes": (
                round(projected_catalog_bytes / 1_000_000, 3)
                if projected_catalog_bytes is not None
                else None
            ),
            "within_c1_60_to_120_mb": (
                60_000_000 <= projected_catalog_bytes <= 120_000_000
                if projected_catalog_bytes is not None
                else None
            ),
            "method": size_method,
            "terms": size_terms,
        },
        "lookups": {
            "basis": "measured; no size-scaling law was measured",
            "cold_open_seconds": receipt.get("timings", {}).get(
                "open_ready_catalog_seconds"
            ),
            "by_id_mean_us": (receipt.get("lookups", {}).get("by_id", {}) or {})
            .get("stats", {})
            .get("mean_us"),
            "by_prefix_mean_us": (
                receipt.get("lookups", {}).get("by_prefix", {}) or {}
            )
            .get("stats", {})
            .get("mean_us"),
            "by_core_mean_us": (receipt.get("lookups", {}).get("by_core", {}) or {})
            .get("stats", {})
            .get("mean_us"),
        },
        "peak_rss": {
            "bytes_per_input_byte": (
                round(rss_slope, 4) if rss_slope is not None else None
            ),
            "projected_average_file_peak_bytes": (
                projected_peak["average_file_bytes"] if projected_peak else None
            ),
            "projected_largest_measured_file_peak_bytes": (
                projected_peak["largest_measured_file_bytes"]
                if projected_peak
                else None
            ),
            "method": (
                "through-origin slope over isolated per-file peaks (peak above the "
                "post-import baseline); zero deltas are excluded"
            ),
        },
        "open": {
            "measured_cold_open_seconds": receipt.get("timings", {}).get(
                "open_ready_catalog_seconds"
            ),
            "basis": "measured on the measured catalog; no size-scaling law is measured",
        },
    }


# ---------------------------------------------------------------------------
# Assertions and the receipt
# ---------------------------------------------------------------------------


def _assertions(receipt: dict) -> dict:
    inputs = receipt.get("inputs", {})
    manifest_check = receipt.get("catalog", {}).get("manifest_check") or {}
    status = receipt.get("catalog", {}).get("status") or {}
    counts = status.get("counts", {})
    file_states = counts.get("files", {}) or {}
    file_total = sum(int(value) for value in file_states.values())
    inventory_files = (receipt.get("catalog", {}).get("inventory") or {}).get(
        "files", []
    )
    lookups = receipt.get("lookups", {})
    per_file = receipt.get("per_file", [])
    rebuild = receipt.get("rebuild", {})
    k1 = receipt.get("k1", {})
    comparison = inputs.get("comparison") or {}
    absent = lookups.get("by_core_absent") or {}
    return {
        "copies_present": bool(inputs.get("before")),
        "files_unchanged": bool(comparison) and not comparison.get("changed"),
        "catalog_covers_every_file": file_total == len(inputs.get("before") or []),
        "all_catalog_files_verified": bool(inventory_files)
        and all(row.get("state") == "verified" for row in inventory_files),
        "no_unreadable_files": (file_states.get("unreadable", 0) or 0) == 0,
        "catalog_matches_manifest": bool(manifest_check)
        and not manifest_check.get("mismatches"),
        "one_unit_per_file": manifest_check.get("one_unit_per_file") is True,
        "fresh_build_ready": (
            (receipt.get("catalog", {}).get("fresh_status") or {}).get("status")
            == "ready"
        ),
        "k1_cores_equal": k1.get("equal") is True,
        "rebuild_ready": (rebuild.get("status") or {}).get("status") == "ready",
        "rebuild_memory_carried": rebuild.get("memory_carried") is True,
        "rebuild_cores_equal": rebuild.get("cores_equal_to_fresh") is True,
        "lookups_answer": (
            (lookups.get("by_id") or {}).get("correct") is True
            and (lookups.get("by_prefix") or {}).get("correct") is True
            and (lookups.get("by_core") or {}).get("correct") is True
            and (absent.get("correct", True) is True)
        ),
        "per_file_children_ok": bool(per_file)
        and all(row.get("ok") for row in per_file),
        "per_file_matches_manifest": bool(per_file)
        and all(row.get("matches_manifest") for row in per_file),
        "per_file_modules_match": bool(per_file)
        and all(row.get("matches_parent_module") for row in per_file),
    }


def _new_receipt() -> dict:
    return {
        "format": "w1-u1-measure-archive-catalog",
        "format_version": 1,
        "outcome": "running",
        "started_at": _utc_now(),
        "finished_at": None,
        "duration_seconds": None,
        "environment": {},
        "modules": [],
        "git": {},
        "inputs": {
            "copies_folder": None,
            "output_folder": None,
            "before": [],
            "after": [],
            "comparison": {},
        },
        "catalog": {},
        "timings": {},
        "per_file": [],
        "lookups": {},
        "k1": {},
        "rebuild": {},
        "projection": {},
        "assertions": {},
        "failures": [],
        "notes": [
            "reads only the supplied copies folder, through ArchiveStore._list_folder "
            "and ArchiveStore._parse_file",
            "per-file peak RSS comes from one fresh child interpreter per file; the "
            "delta is measured above that child's post-import baseline",
            "per-file parse timings run after the build on a warm page cache; the "
            "fresh build's own wall time includes its cold first pass",
            "K1 compares a fresh-build core_memory with today's all_ap_cores() on the "
            "same copies",
            "rebuild timing forges schema_version 0 so open() republishes generation 1 "
            "with carried memory and build_in_background() commits generation 2",
            "the year projection uses its stated targets, never the measured folder's "
            "census, as its parameters",
            "open timing is measured on the measured catalog; no size-scaling law is "
            "measured",
        ],
        "artifacts": {},
        "error": None,
    }


def _environment_snapshot(scratch: Path, runtime: Path, output: Path) -> dict:
    import tempfile

    return {
        "script_path": str(SCRIPT_PATH),
        "script_sha256": _sha256_file(SCRIPT_PATH),
        "repo_root": str(REPO_ROOT),
        "python_version": sys.version,
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "host_family": _host_family(),
        "os_name": os.name,
        "working_directory": os.getcwd(),
        "tmp_root": str(_tmp_root()),
        "tmpdir": str(scratch),
        "tempfile_gettempdir": tempfile.gettempdir(),
        "tmpdir_isolated": _is_within(tempfile.gettempdir(), _tmp_root()),
        "runtime_dir": str(runtime),
        "workflowy_mcp_test_runtime_dir": os.environ.get(
            "WORKFLOWY_MCP_TEST_RUNTIME_DIR"
        ),
        "pythonpycacheprefix": os.environ.get("PYTHONPYCACHEPREFIX"),
        "sys_pycache_prefix": sys.pycache_prefix,
        "output_dir": str(output),
    }


def _module_proof() -> "tuple[list[dict], list[dict]]":
    import importlib

    proof = []
    for name in PROOF_MODULES:
        module = importlib.import_module(name)
        filename = getattr(module, "__file__", None)
        if not filename:
            raise EnvironmentProblem(
                f"module {name} has no __file__; refusing to measure it"
            )
        path = Path(filename).resolve()
        proof.append(
            {
                "name": name,
                "path": str(path),
                "bytes": path.stat().st_size if path.exists() else None,
                "sha256": _sha256_file(path) if path.exists() else None,
                "under_checkout": _is_within(path, REPO_ROOT),
            }
        )
    foreign = [row for row in proof if not row["under_checkout"]]
    return proof, foreign


def _import_error_message(exc: BaseException) -> str:
    name = getattr(exc, "name", None) or str(exc)
    lines = [
        "cannot import the workflowy_mcp package this measurement measures.",
        f"  script checkout: {REPO_ROOT}",
        f"  interpreter: {sys.executable}",
    ]
    if name == "workflowy_mcp" or str(name).startswith("workflowy_mcp."):
        lines.append(f"  missing module: {name}")
        lines.append(
            "Run with this worktree's src on PYTHONPATH (e.g. "
            f"PYTHONPATH={REPO_ROOT / 'src'}) or from its venv; this script "
            "never edits sys.path."
        )
    else:
        lines.append(f"  missing dependency: {name}")
        lines.append(
            "Use the project's measurement venv; this script does not install packages."
        )
    return "\n".join(lines)


def _foreign_module_message(foreign) -> str:
    lines = [
        "workflowy_mcp was imported from outside this checkout; refusing to "
        "measure another tree.",
        f"  script checkout: {REPO_ROOT}",
        "  imported modules:",
    ]
    for row in foreign:
        lines.append(f"    {row['name']}: {row['path']}")
    lines.append(
        "Run the interpreter that loads this worktree (PYTHONPATH=<worktree>/src "
        "or its venv). No sys.path editing is done."
    )
    return "\n".join(lines)


def _git_state() -> dict:
    state = {"head": None, "status_porcelain": None, "error": None}
    try:
        state["head"] = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        state["status_porcelain"] = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).splitlines()
        state["tree"] = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD^{tree}"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except Exception as exc:  # noqa: BLE001 - evidence, never a blocker
        state["error"] = f"{type(exc).__name__}: {exc}"
    return state


# ---------------------------------------------------------------------------
# The measurement
# ---------------------------------------------------------------------------


def _measure(copies: Path, output: Path, scratch: Path, runtime: Path, receipt: dict) -> None:
    from workflowy_mcp.archive_store import ArchiveStore

    catalog_path = output / "archive_catalog.sqlite3"
    receipt["catalog"]["path"] = str(catalog_path)
    receipt["catalog"]["preexisting_removed"] = _remove_catalog_family(catalog_path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        if Path(str(catalog_path) + suffix).exists():
            raise MeasurementFailure(
                f"an earlier catalog file could not be cleared: {catalog_path}{suffix}"
            )

    store = ArchiveStore(
        folder_provider=lambda: str(copies), catalog_path=catalog_path
    )
    before = _manifest(store, copies)
    if not before:
        raise MeasurementFailure(f"no *.json files were found in {copies}")
    receipt["inputs"]["before"] = before
    receipt["inputs"]["summary"] = _manifest_summary(before)

    try:
        catalog = store.catalog
        fresh_open_seconds, _ = _timed(catalog.open)
        receipt["timings"]["fresh_open_seconds"] = fresh_open_seconds
        open_status = catalog.status()
        receipt["catalog"]["fresh_open_status"] = open_status
        if open_status.get("status") != "building":
            raise MeasurementFailure(
                "a fresh catalog did not open in status 'building': "
                f"{open_status.get('status')} ({open_status.get('reason')})"
            )

        verify, install = catalog._verify, catalog._install
        phases = {"verify": 0.0, "install": 0.0}
        def timed_verify(*args, **kwargs):
            seconds, value = _timed(lambda: verify(*args, **kwargs))
            phases["verify"] += seconds
            return value
        def timed_install(*args, **kwargs):
            seconds, value = _timed(lambda: install(*args, **kwargs))
            phases["install"] += seconds
            return value
        catalog._verify, catalog._install = timed_verify, timed_install
        try:
            fresh_build_seconds, _ = _timed(catalog.build_in_background)
        finally:
            catalog._verify, catalog._install = verify, install
        receipt["timings"]["fresh_verify_seconds"] = phases["verify"]
        receipt["timings"]["fresh_install_seconds"] = phases["install"]
        receipt["timings"]["fresh_build_seconds"] = fresh_build_seconds
        fresh_status = catalog.status()
        receipt["catalog"]["fresh_status"] = fresh_status
        if fresh_status.get("status") != "ready":
            raise MeasurementFailure(
                "the fresh build did not finish 'ready': "
                f"{fresh_status.get('status')} ({fresh_status.get('reason')})"
            )

        with catalog.read_decision() as read:
            receipt["catalog"]["envelope"] = dict(read.envelope)
            inventory = read.inventory()
            receipt["catalog"]["status"] = read.status()
            receipt["catalog"]["inventory"] = _inventory_summary(inventory)
        receipt["catalog"]["manifest_check"] = _catalog_manifest_check(before, inventory)

        receipt["lookups"] = _measure_lookups(catalog)

        catalog.close()
        receipt["catalog"]["size"] = _measure_catalog_storage(catalog_path)
        cold_open_seconds, _ = _timed(catalog.open)
        receipt["timings"]["open_ready_catalog_seconds"] = cold_open_seconds
        receipt["catalog"]["open_ready_status"] = catalog.status()

        receipt["k1"], fresh_cores = _k1(catalog, copies, runtime)
        gc.collect()  # release the completed resident-store comparison's cycle

        catalog.close()
        _forge_schema_version(catalog_path, "0")
        rebuild_open_seconds, _ = _timed(catalog.open)
        receipt["timings"]["rebuild_open_seconds"] = rebuild_open_seconds
        rebuild_open_status = catalog.status()
        receipt["rebuild"]["open_status"] = rebuild_open_status

        rebuild_build_seconds, _ = _timed(catalog.build_in_background)
        receipt["timings"]["rebuild_build_seconds"] = rebuild_build_seconds
        rebuild_status = catalog.status()
        receipt["rebuild"]["status"] = rebuild_status
        with catalog.read_decision() as read:
            rebuilt_cores = sorted(
                row[0] for row in read.conn.execute("SELECT core FROM core_memory")
            )
            receipt["rebuild"]["generation"] = read.envelope.get("generation")
        receipt["rebuild"]["core_count"] = len(rebuilt_cores)
        receipt["rebuild"]["cores_equal_to_fresh"] = rebuilt_cores == fresh_cores
        memory = rebuild_status.get("memory") or {}
        receipt["rebuild"]["memory_carried"] = bool(memory.get("memory_carried"))
        receipt["rebuild"]["memory_started_at"] = memory.get("memory_started_at")
        receipt["rebuild"]["memory_gaps"] = memory.get("gaps")
        catalog.close()
        receipt["catalog"]["size_after_rebuild"] = _measure_catalog_storage(catalog_path)
        receipt["rebuild"]["aside_files"] = sorted(
            path.name for path in catalog_path.parent.glob("archive_catalog.*.sqlite3*")
        )
        receipt["timings"]["rebuild_total_seconds"] = (
            rebuild_open_seconds + rebuild_build_seconds
        )

        receipt["per_file"] = []
        expected_module = next(
            (
                row["path"]
                for row in receipt.get("modules", [])
                if row.get("name") == "workflowy_mcp.archive_store"
            ),
            None,
        )
        for index, row in enumerate(before):
            child = _spawn_peak_child(copies, output, scratch, row, index)
            child["matches_parent_module"] = (
                expected_module is not None
                and child.get("archive_store_module") == expected_module
            )
            receipt["per_file"].append(child)

        mismatches = []
        expected_counts = (receipt.get("catalog", {}).get("manifest_check") or {}).get(
            "unit_record_counts", {}
        )
        for row in receipt["per_file"]:
            expected = expected_counts.get(row.get("manifest_name"))
            if row.get("ok") and row.get("record_count") != expected:
                mismatches.append(
                    {
                        "name": row.get("manifest_name"),
                        "catalog_record_count": expected,
                        "file_record_count": row.get("record_count"),
                    }
                )
        receipt["catalog"]["manifest_check"]["record_count_mismatches"] = mismatches
    finally:
        if before and not receipt["inputs"]["comparison"]:
            try:
                after = _manifest(store, copies)
                receipt["inputs"]["after"] = after
                receipt["inputs"]["comparison"] = _compare_manifests(before, after)
            except Exception as exc:  # noqa: BLE001 - reported, never replaces the cause
                receipt["notes"].append(
                    f"after-manifest could not be taken: {type(exc).__name__}: {exc}"
                )


def _print_summary(receipt: dict, receipt_path: Path) -> None:
    print(f"measurement: {receipt.get('outcome')} -> {receipt_path}")
    summary = (receipt.get("inputs", {}) or {}).get("summary") or {}
    print(
        f"  copies: {summary.get('file_count', 0)} files, "
        f"{summary.get('total_bytes', 0)} bytes"
    )
    timings = receipt.get("timings", {}) or {}
    for key in (
        "fresh_open_seconds",
        "fresh_build_seconds",
        "rebuild_open_seconds",
        "rebuild_build_seconds",
        "open_ready_catalog_seconds",
    ):
        value = timings.get(key)
        if value is not None:
            print(f"  {key}: {value:.3f} s")
    catalog = receipt.get("catalog", {}) or {}
    size = catalog.get("size") or {}
    print(f"  catalog: {size.get('total_bytes', 0)} bytes ({catalog.get('path')})")
    k1 = receipt.get("k1", {}) or {}
    print(
        "  K1: equal={equal} catalog={catalog_count} today={today_count}".format(
            equal=k1.get("equal"),
            catalog_count=k1.get("catalog_count"),
            today_count=k1.get("today_count"),
        )
    )
    lookups = receipt.get("lookups", {}) or {}
    for name in ("by_id", "by_prefix", "by_core"):
        stats = (lookups.get(name) or {}).get("stats") or {}
        if stats.get("mean_us") is not None:
            print(f"  {name}: {stats['mean_us']} us mean")
    projection = receipt.get("projection", {}) or {}
    build = projection.get("build", {}) or {}
    catalog_size = projection.get("catalog_size", {}) or {}
    if build.get("projected_whole_build_seconds") is not None:
        print(
            "  year build projection: "
            f"{build['projected_whole_build_seconds']} s; "
            f"catalog {catalog_size.get('projected_megabytes')} MB"
        )
    failures = receipt.get("failures") or []
    if failures:
        print(f"  failures: {', '.join(str(item) for item in failures)}")
    if receipt.get("error"):
        print(f"  error: {receipt['error']}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure W1-U1's archive catalog on copies of v1 archive files "
            "(W1-U1 §9; C-1 K1)."
        ),
        epilog=(
            "Reads only the supplied copies folder through ArchiveStore's existing "
            "lister and parser; writes only the catalog and measurement.json under "
            "the output folder."
        ),
    )
    parser.add_argument(
        "copies_folder",
        nargs="?",
        help="folder holding copies of the v1 archive JSON files",
    )
    parser.add_argument(
        "output_folder",
        nargs="?",
        help="folder for archive_catalog.sqlite3 and measurement.json",
    )
    parser.add_argument("--peak-rss-child", metavar="FILE", help=argparse.SUPPRESS)
    parser.add_argument("--peak-rss-result", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--child-runtime", metavar="DIR", help=argparse.SUPPRESS)
    parser.add_argument("--child-tmp", metavar="DIR", help=argparse.SUPPRESS)
    parser.add_argument("--child-folder", metavar="DIR", help=argparse.SUPPRESS)
    return parser


# @beacon[
#   id=archive-catalog@measure,
#   role=main: copies-only catalog measurement entry point,
#   slice_labels=nexus--archives,
#   kind=ast,
#   comment=The one measurement entry point: reads only the supplied copies through ArchiveStore's lister and parser, times the fresh build and a schema-forced rebuild, measures per-file peak RSS in isolated children, times exact/prefix/core lookups, runs C-1 K1 against today's all_ap_cores(), and projects W1-U1 §6.10's year from measured rates.,
# ]
def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.peak_rss_child:
        if not (args.peak_rss_result and args.child_runtime and args.child_tmp):
            parser.error(
                "--peak-rss-child requires --peak-rss-result, --child-runtime "
                "and --child-tmp"
            )
        return _peak_child_main(args)
    if not args.copies_folder or not args.output_folder:
        parser.error("the copies folder and the output folder are required")

    started = time.perf_counter()
    receipt = _new_receipt()
    output = Path(args.output_folder).expanduser()
    scratch = None
    exit_code = EXIT_ENV
    try:
        copies = Path(args.copies_folder).expanduser().resolve()
        output = output.resolve()
        receipt["inputs"]["copies_folder"] = str(copies)
        receipt["inputs"]["output_folder"] = str(output)
        scratch, runtime = _prepare_run_dirs(copies, output)
        receipt["environment"] = _environment_snapshot(scratch, runtime, output)
        receipt["environment"]["output_inside_copies"] = _is_within(output, copies)
        if not receipt["environment"]["tmpdir_isolated"]:
            raise EnvironmentProblem(
                "tempfile is not isolated under the allowed scratch root"
            )
        try:
            modules, foreign = _module_proof()
        except (ModuleNotFoundError, ImportError) as exc:
            raise EnvironmentProblem(_import_error_message(exc)) from exc
        receipt["modules"] = modules
        if foreign:
            raise EnvironmentProblem(_foreign_module_message(foreign))
        receipt["git"] = _git_state()

        _measure(copies, output, scratch, runtime, receipt)
        receipt["projection"] = _projection(receipt)
        receipt["assertions"] = _assertions(receipt)
        failures = [name for name, ok in receipt["assertions"].items() if not ok]
        receipt["failures"] = failures
        receipt["outcome"] = "ok" if not failures else "verify_failed"
        exit_code = 0 if not failures else EXIT_VERIFY
    except EnvironmentProblem as exc:
        receipt["outcome"] = "environment_failed"
        receipt["error"] = str(exc)
        receipt["failures"] = ["environment"]
        print(f"ERROR: {exc}", file=sys.stderr)
        exit_code = EXIT_ENV
    except MeasurementFailure as exc:
        receipt["outcome"] = "failed"
        receipt["error"] = str(exc)
        receipt["failures"] = ["measurement"]
        print(f"ERROR: {exc}", file=sys.stderr)
        exit_code = 1
    except Exception as exc:  # noqa: BLE001 - receipt first, traceback second
        receipt["outcome"] = "failed"
        receipt["error"] = f"{type(exc).__name__}: {exc}"
        receipt["traceback"] = traceback.format_exc()
        receipt["failures"] = ["exception"]
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        receipt["finished_at"] = _utc_now()
        receipt["duration_seconds"] = round(time.perf_counter() - started, 6)
        receipt["artifacts"] = {
            "measurement_json": str(output / "measurement.json"),
            "catalog": str(output / "archive_catalog.sqlite3"),
            "runtime_dir": str(output / "runtime"),
            "scratch_dir": str(scratch) if scratch is not None else None,
            "scratch_removed": False,
        }
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
            receipt["artifacts"]["scratch_removed"] = not scratch.exists()
        try:
            if output.is_dir():
                _write_json(output / "measurement.json", receipt)
                _print_summary(receipt, output / "measurement.json")
            else:
                print(
                    f"ERROR: the output folder is not available: {output}",
                    file=sys.stderr,
                )
        except Exception as exc:  # noqa: BLE001 - never hide the measurement result
            print(
                f"ERROR: could not write measurement.json: {exc}", file=sys.stderr
            )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
