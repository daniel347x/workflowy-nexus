"""Adopted-copy manifest and strict, opt-in fixture loading for archive U0.

This module never obtains data. Adoption takes already copied files, checks the
committed byte pins, and describes projections without changing source records.
The lane files deliberately do not match pytest's ordinary ``test_*.py`` glob.
Unavailable input is an error when requested, not a skip or a passing cell.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

from workflowy_mcp.node_archive import nodes_sha256

ENV_ROOT = "NEXUS_ARCHIVE_FIXTURE_ROOT"
PIN_PATH = Path(__file__).with_name("fixture-pins.json")
MANAGER = "adee3c89-5cf4-4c77-8887-a7c08b28f5cf"
ARCHIVES = "e48fa9bb-0230-417b-990a-d23bf73b18d8"
AP = re.compile(r"^\s*\[ap:([A-Z0-9]+)\]", re.I)
ORIGINAL_F3 = {"bytes": 209159642, "nodes": 52036}


class FixtureError(AssertionError):
    """A selected real-data lane cannot prove its inputs."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def fixture_root() -> Path:
    value = os.environ.get(ENV_ROOT)
    if not value:
        raise FixtureError(f"lane not selected: set {ENV_ROOT} to the adopted U0 directory")
    root = Path(value)
    if not root.is_absolute() or not root.is_dir():
        raise FixtureError(f"{ENV_ROOT} must name an existing absolute fixture directory: {value!r}")
    return root


def fixture_path(root: Path, relative: str) -> Path:
    path = root / relative
    if Path(relative).is_absolute() or not path.resolve().is_relative_to(root.resolve()):
        raise FixtureError(f"fixture path escapes isolated root: {relative!r}")
    if path.is_symlink():
        raise FixtureError(f"fixture must be a copy, not a symlink: {relative}")
    return path


def verified_bytes(root: Path, pin: dict) -> bytes:
    path = fixture_path(root, pin["path"])
    try:
        data = path.read_bytes()
    except OSError as error:
        raise FixtureError(f"fixture unavailable: {pin['path']}: {error}") from error
    if len(data) != pin["bytes"]:
        raise FixtureError(f"fixture size mismatch: {pin['path']}: {len(data)} != {pin['bytes']}")
    actual = digest(data)
    if actual != pin["sha256"]:
        raise FixtureError(f"fixture sha256 mismatch: {pin['path']}: {actual} != {pin['sha256']}")
    return data


def records_from(document: dict) -> list[dict]:
    records = document.get("nodes_export", document).get("nodes")
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        raise FixtureError("fixture has no node-record list")
    ids = [row.get("id") for row in records]
    if any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids):
        raise FixtureError("fixture has missing or duplicate record UUIDs")
    return records


@dataclass
class FrozenFixture:
    """The parsed document and identity of the exact byte string loaded."""

    root: Path
    pin: dict
    document: dict
    records: list[dict]

    def recheck(self) -> None:
        path = fixture_path(self.root, self.pin["path"])
        if file_sha256(path) != self.pin["sha256"]:
            raise FixtureError(f"fixture changed during the run: {self.pin['path']}")


def load_pinned(root: Path, pin: dict, *, timings: dict | None = None) -> FrozenFixture:
    started = time.perf_counter()
    raw = verified_bytes(root, pin)
    verified = time.perf_counter()
    document = json.loads(raw)
    parsed = time.perf_counter()
    records = records_from(document)
    if pin.get("nodes") is not None and len(records) != pin["nodes"]:
        raise FixtureError(f"fixture node-count mismatch: {pin['path']}")
    if "nodes_sha256" in pin:
        actual = nodes_sha256(records)
        if actual != pin["nodes_sha256"] or document["archive"]["nodes_sha256"] != actual:
            raise FixtureError(f"fixture canonical nodes_sha256 mismatch: {pin['path']}")
    if timings is not None:
        timings[pin["path"]] = {"read_hash_s": verified - started, "json_parse_s": parsed - verified,
                                "record_validation_s": time.perf_counter() - parsed}
    return FrozenFixture(root, dict(pin), document, records)


def load_manifest(root: Path) -> dict:
    try:
        manifest = json.loads((root / "fixture-manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise FixtureError(f"fixture manifest unavailable or invalid: {error}") from error
    if manifest.get("schema") != "archive-u0-fixtures/1":
        raise FixtureError("unsupported fixture manifest schema")
    if set(manifest.get("fixtures", {})) != {f"F{i}" for i in range(1, 11)}:
        raise FixtureError("manifest must disposition every fixture F1–F10")
    return manifest


def load_fixture(root: Path, fixture_id: str, *, timings: dict | None = None) -> list[FrozenFixture]:
    """Require every member, with committed pins for the real adopted inputs."""
    manifest = load_manifest(root)
    entry = manifest["fixtures"].get(fixture_id)
    if entry is None or entry.get("availability") != "present":
        raise FixtureError(f"{fixture_id} unavailable: {(entry or {}).get('reason', 'not declared')}")
    pins = json.loads(PIN_PATH.read_text(encoding="utf-8"))["files"]
    loaded = []
    for member in entry["files"]:
        if member["path"] in pins:
            for key, expected in pins[member["path"]].items():
                if member.get(key) != expected:
                    raise FixtureError(f"manifest disagrees with committed {key} pin: {member['path']}")
        loaded.append(load_pinned(root, member, timings=timings))
    if not loaded:
        raise FixtureError(f"{fixture_id} declares no input files")
    return loaded


def compact_bytes(record: dict) -> int:
    return len(json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())


def children_index(records: list[dict]) -> dict[str, list[str]]:
    children = defaultdict(list)
    for row in records:
        children[row.get("parent_id") or row.get("parentId")].append(row["id"])
    return children


def descendants(roots: list[str], children: dict[str, list[str]]) -> set[str]:
    """Cycle-safe projection only; deliberately malformed records stay malformed."""
    seen, todo = set(), list(roots)
    while todo:
        node_id = todo.pop()
        if node_id not in seen:
            seen.add(node_id)
            todo.extend(children.get(node_id, ()))
    return seen


def unique_prefix(records: list[dict], prefix: str) -> str:
    matches = [row["id"] for row in records if row["id"].startswith(prefix)]
    if len(matches) != 1:
        raise FixtureError(f"expected one frozen record for prefix {prefix}: {matches}")
    return matches[0]


def snapshot_facts(records: list[dict]) -> tuple[dict, dict[str, list[dict]]]:
    by_id = {row["id"]: row for row in records}
    children = children_index(records)
    ap_ids = defaultdict(list)
    for row in records:
        match = AP.match(row.get("name") or "")
        if match:
            ap_ids[match[1].upper()].append(row["id"])

    def ap(core):
        matches = ap_ids[core]
        if len(matches) != 1:
            raise FixtureError(f"frozen AP {core} absent or ambiguous: {matches}")
        return matches[0]

    sizes = {row["id"]: compact_bytes(row) for row in records}

    def shape(node_id):
        members = descendants([node_id], children)
        row = by_id[node_id]
        return {"id": node_id, "name": row.get("name"), "nodes": len(members),
                "compact_record_bytes": sum(sizes[value] for value in members),
                "note_sha256": digest((row.get("note") or "").encode()),
                "createdAt": row.get("createdAt"), "modifiedAt": row.get("modifiedAt"),
                "children": [{"id": value, "name": by_id[value].get("name"),
                              "nodes": len(descendants([value], children)),
                              "compact_record_bytes": sum(sizes[v] for v in descendants([value], children))}
                             for value in children.get(node_id, ())]}

    programs = {core: shape(ap(core)) for core in ("Z362II", "76BXW7")}
    states = {core: {"id": ap(core), "name": by_id[ap(core)]["name"],
                     "version": (re.search(r"\bv\d+\b", by_id[ap(core)]["name"]) or [None])[0],
                     "note_sha256": digest((by_id[ap(core)].get("note") or "").encode())}
              for core in ("54KY9F", "X772BQ")}
    cycle_ids = [unique_prefix(records, prefix) for prefix in (
        "6a8ef8b0", "a4ea5820", "74f1a6e1", "9ee6e110", "c7a29bde", "c1befb39", "de71e476")]
    malformed = descendants(cycle_ids, children)
    manager_ids = descendants([MANAGER], children)
    day_ids = {node_id for node_id in manager_ids if datetime.fromtimestamp(
        by_id[node_id].get("createdAt") or 0, tz=timezone.utc
    ).astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d") == "2026-11-02"}
    program_ids = set().union(*(descendants([entry["id"]], children) for entry in programs.values()))
    n02 = shape(ap("TU079L"))
    facts = {
        "nodes": len(records), "delta_from_original_F3": {"nodes": len(records) - ORIGINAL_F3["nodes"]},
        "programs": programs, "conductor_states": states, "N02_prime": n02,
        "N02_close_inputs": {prefix: shape(unique_prefix(records, prefix))
                             for prefix in ("ae39137b", "1e1f9c06", "7045b18d")},
        "F4": {"cycle_records": [{"id": value, "parent_id": by_id[value].get("parent_id")}
                                 for value in cycle_ids], "dependent_nodes_including_cycles": len(malformed)},
        "blank_name": shape("1ac7821a-72e7-26d1-793e-d2c0b095e551"),
        "unexported_session_block": shape(unique_prefix(records, "1bfde150")),
        "F5_real_day": {"day": "2026-11-02", "zone": "America/New_York", "nodes": len(day_ids),
                        "compact_record_bytes": sum(sizes[value] for value in day_ids),
                        "original_nodes": 1378, "original_approx_bytes": 17350000},
        "duplicate_leading_AP_cores": {core: ids for core, ids in ap_ids.items() if len(ids) > 1},
    }
    projections = {"F4-cycles": [row for row in records if row["id"] in malformed],
                   "F5-real-day": [row for row in records if row["id"] in day_ids],
                   "F9-programs": [row for row in records if row["id"] in program_ids]}
    return facts, projections


def describe_loaded(fixture: FrozenFixture, *, provenance: str, reason: str, archive=False) -> dict:
    """Describe already verified bytes without parsing the large snapshot again."""
    pin = {"path": fixture.pin["path"], "bytes": fixture.pin["bytes"], "sha256": fixture.pin["sha256"], "nodes": len(fixture.records),
           "provenance": provenance, "reason": reason}
    if archive:
        pin["nodes_sha256"] = nodes_sha256(fixture.records)
        if pin["nodes_sha256"] != fixture.document["archive"]["nodes_sha256"]:
            raise FixtureError(f"archive canonical hash mismatch: {fixture.pin['path']}")
    return pin


def describe_file(root: Path, path: str, *, provenance: str, reason: str, archive=False) -> dict:
    raw = fixture_path(root, path).read_bytes()
    document = json.loads(raw)
    fixture = FrozenFixture(root, {"path": path, "bytes": len(raw), "sha256": digest(raw)}, document, records_from(document))
    return describe_loaded(fixture, provenance=provenance, reason=reason, archive=archive)


def adopt_copies(root: Path) -> dict:
    """Verify the kept copies; build the manifest and actual-record projections."""
    pins = json.loads(PIN_PATH.read_text(encoding="utf-8"))["files"]
    files = {}
    snapshot = None
    for path, expected in pins.items():
        pin = {"path": path, **expected}
        fixture = load_pinned(root, pin)
        files[path] = describe_loaded(fixture, provenance="successor" if path.startswith("fixtures/F3-") else "real copy",
                                     reason="adopted frozen copy; original bytes unchanged", archive="archive" in fixture.document)
        fixture.recheck()
        if path.startswith("fixtures/F3-"):
            snapshot = fixture
    if snapshot is None:
        raise FixtureError("no adopted F3′ snapshot")
    facts, projections = snapshot_facts(snapshot.records)
    facts["delta_from_original_F3"]["bytes"] = snapshot.pin["bytes"] - ORIGINAL_F3["bytes"]
    entries = {}
    entries["F1"] = {"availability": "present", "files": [files["fixtures/f2/manager-sessions-100-199.json"]],
                      "reason": "real large legacy archive; canonical hash recomputed by node_archive.nodes_sha256"}
    entries["F2"] = {"availability": "present", "files": [value for key, value in files.items() if "/f2/" in key],
                      "reason": "all nine copied real v1 files"}
    entries["F3"] = {"availability": "present", "files": [files[snapshot.pin["path"]]],
                      "provenance": "successor", "reason": "F3′, NOT original F3; original rotated away",
                      "original": {**ORIGINAL_F3, "availability": "unavailable", "reason": "rotated away"}}
    projection_dir = root / "fixtures" / "projections"
    projection_dir.mkdir(parents=True, exist_ok=True)
    for fixture_id, key in (("F4", "F4-cycles"), ("F5", "F5-real-day"), ("F9", "F9-programs")):
        path = f"fixtures/projections/{key}.json"
        raw = (json.dumps({"nodes": projections[key]}, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        destination = root / path
        if destination.exists():
            if destination.read_bytes() != raw:
                raise FixtureError(f"adoption would overwrite different projection bytes: {path}")
        else:
            destination.write_bytes(raw)
        entries[fixture_id] = {"availability": "present", "files": [describe_file(
            root, path, provenance="regenerated", reason="verbatim real-record projection from adopted F3′; not old F3 bytes")],
            "reason": "extracted from frozen successor; original record values preserved"}
    for fixture_id, reason in {
        "F6": "kept recon generator only; maintained healthy generator and outputs pending AP-collision disposition",
        "F7": "kept recon partition/log generator only; outputs not kept or rebuilt",
        "F8": "replay recipe only; maintained cadence-replay generator and outputs not yet built",
        "F10": "prior WSL reference only; native B1 waits for daemon-fixes U01 stage 2",
    }.items():
        availability = "unavailable" if fixture_id == "F10" else "generator-only"
        entries[fixture_id] = {"availability": availability, "files": [], "path": None,
                              "bytes": None, "sha256": None, "nodes": None,
                              "provenance": availability, "reason": reason}
    entries["F5"]["seg_daily_14"] = {"availability": "generator-only", "reason": "historical data file not kept; regenerate with new hashes"}
    result = {"schema": "archive-u0-fixtures/1", "storage": "WSL DrvFs /mnt/e",
              "snapshot_envelope": {key: value for key, value in snapshot.document.items() if key != "nodes_export"},
              "chronology_correction": "Filename 03:41:24 is not UTC: the pinned envelope is 08:41:24.035073Z; v1084 is already frozen in these bytes.",
              "fixtures": entries, "snapshot_facts": facts}
    (root / "fixture-manifest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    snapshot.recheck()
    return result
