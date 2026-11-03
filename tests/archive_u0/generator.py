"""Deterministic real-record clones, using the production archive authority.

Port of recon-b/make_synth's pool/pass model. A byte target selects whole source
records, then identity/parent closure (and both source-collision definitions) is
included. Consequently the target is a source-budget, NOT a file-size cap.
Bare eight-hex prose is deliberately unchanged: it also denotes commit hashes.
"""

from __future__ import annotations

from collections import defaultdict
import copy
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import uuid

from workflowy_mcp.archive_store import _archive_nest
from workflowy_mcp.client.api_client_nexus import _split_leading_ap_handle
from workflowy_mcp.node_archive import build_archive_document, nodes_sha256, parse_archive, serialize_archive

from archive_u0.fixtures import (
    ARCHIVES, MANAGER, FixtureError, compact_bytes, digest, file_sha256,
    load_fixture, load_manifest,
)

NS = uuid.UUID("6f1c2b1e-9a43-4d8e-8a51-0c1b7f3e2d10")
SEED = "archive-u0-ruling-5ARU0P-v1"
AP_TOKEN = re.compile(r"\[ap:([A-Z0-9]+)\]", re.I)
UUID_TOKEN = re.compile(r"(?<![\w-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![\w-])", re.I)
COLLISION_RULE = "earliest createdAt; tie: lexicographically smaller UUID"


def definition_core(record: dict) -> str | None:
    return _split_leading_ap_handle(record.get("name") or "")["core"]


def referenced_cores(records: list[dict]) -> set[str]:
    return {match[1].upper() for row in records for key in ("name", "note")
            for match in AP_TOKEN.finditer(row.get(key) or "")}


def new_id(seed: str, pass_number: int, old_id: str) -> str:
    return str(uuid.uuid5(NS, f"{seed}:{pass_number}:{old_id}"))


def fresh_core(seed: str, pass_number: int, old_id: str, used: set[str]) -> str:
    nonce = 0
    while True:
        value = int.from_bytes(hashlib.sha256(f"{seed}:{pass_number}:{old_id}:{nonce}".encode()).digest(), "big") % (36 ** 6)
        chars = []
        for _ in range(6):
            value, digit = divmod(value, 36)
            chars.append("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"[digit])
        core = "".join(reversed(chars))
        if core not in used:
            used.add(core)
            return core
        nonce += 1


@dataclass
class SourcePool:
    records: list[dict]
    reserved_cores: set[str]
    inputs: list[dict] = field(default_factory=list)

    def __post_init__(self):
        self.by_id = {row["id"]: row for row in self.records}
        if len(self.by_id) != len(self.records) or not self.records:
            raise FixtureError("generator pool must be nonempty with unique UUIDs")
        self.definitions = defaultdict(list)
        for row in self.records:
            core = definition_core(row)
            if core:
                self.definitions[core].append(row["id"])
        self.chosen = {core: min(ids, key=lambda nid: (self.by_id[nid].get("createdAt") or 0, nid))
                       for core, ids in self.definitions.items()}
        self.reserved_cores = set(self.reserved_cores) | referenced_cores(self.records)
        self.dependencies = {}
        for row in self.records:
            deps = {self.chosen[m[1].upper()] for key in ("name", "note")
                    for m in AP_TOKEN.finditer(row.get(key) or "") if m[1].upper() in self.chosen}
            deps.update(m[0].lower() for key in ("name", "note") for m in UUID_TOKEN.finditer(row.get(key) or "")
                        if m[0].lower() in self.by_id)
            parent = row.get("parent_id") or row.get("parentId")
            if parent in self.by_id:
                deps.add(parent)
            self.dependencies[row["id"]] = deps
        self.sizes = {row["id"]: compact_bytes(row) for row in self.records}

    def closed_selection(self, selected: set[str]) -> set[str]:
        """Whole-record closure: never manufacture an unresolved clone citation."""
        selected = set(selected)
        for ids in self.definitions.values():
            if len(ids) > 1:
                selected.update(ids)  # ruling: both real definitions in every corpus
        todo = list(selected)
        while todo:
            for target in self.dependencies[todo.pop()]:
                if target not in selected:
                    selected.add(target)
                    todo.append(target)
        return selected


def load_pool(root: Path) -> SourcePool:
    """Load each verified real input once; retain the recon's complete pool."""
    archives = load_fixture(root, "F2")
    reserved = set()
    for fixture in archives:
        reserved.update(referenced_cores(fixture.records))
    first = next(f for f in archives if f.pin["path"].endswith("manager-sessions-100-199.json"))
    pool = list(first.records)
    snapshot = load_fixture(root, "F3")[0]
    reserved.update(referenced_cores(snapshot.records))
    children = defaultdict(list)
    for row in snapshot.records:
        children[row.get("parent_id")].append(row)
    for siblings in children.values():
        siblings.sort(key=lambda row: row.get("priority", 0))
    roots = [row for row in children[MANAGER] if (row.get("name") or "").startswith("Manager-Session-")]
    roots += [row for row in children[ARCHIVES] if (row.get("name") or "").startswith("ARCHIVED")]
    seen = {row["id"] for row in pool}
    for row in roots:
        todo = [row]
        while todo:
            current = todo.pop()
            if current["id"] in seen:
                raise FixtureError(f"overlapping/cyclic generator pool UUID: {current['id']}")
            seen.add(current["id"])
            pool.append(current)
            todo.extend(reversed(children.get(current["id"], ())))
    for fixture in archives + [snapshot]:
        fixture.recheck()
    return SourcePool(pool, reserved, [f.pin for f in archives + [snapshot]])


def clone_pass(pool: SourcePool, selected: set[str], pass_number: int, seed: str, used: set[str], root_id: str):
    ids = {nid: new_id(seed, pass_number, nid) for nid in pool.by_id}
    cores = {nid: fresh_core(seed, pass_number, nid, used) for nid in sorted(pool.by_id) if definition_core(pool.by_id[nid])}
    output, identities, collisions = [], [], []

    def text(value, source_id, field_name):
        if not isinstance(value, str):
            return value

        def ap(match):
            core = match[1].upper()
            target = pool.chosen.get(core)
            if target is None:
                return match[0]
            if len(pool.definitions[core]) > 1:
                collisions.append({"pass": pass_number, "record": source_id, "field": field_name,
                                   "source_collision": {"core": core, "definitions": sorted(pool.definitions[core]),
                                                        "chosen": target, "rule": COLLISION_RULE}})
            return f"[ap:{cores[target]}]"

        return UUID_TOKEN.sub(lambda m: ids.get(m[0].lower(), m[0]), AP_TOKEN.sub(ap, value))

    for original in pool.records:
        nid = original["id"]
        if nid not in selected:
            continue
        record = copy.deepcopy(original)
        record["id"] = ids[nid]
        split = _split_leading_ap_handle(original.get("name") or "")
        if split["core"]:
            prefix_len = len(split["decoration"]) + len(split["token"])
            record["name"] = split["decoration"] + f"[ap:{cores[nid]}]" + text(original["name"][prefix_len:], nid, "name")
        else:
            record["name"] = text(original.get("name"), nid, "name")
        if "note" in original:
            record["note"] = text(original["note"], nid, "note")
        parent = original.get("parent_id") or original.get("parentId")
        record["parent_id"] = ids[parent] if parent in selected else root_id
        if "parentId" in record:
            record["parentId"] = record["parent_id"]
        output.append(record)
        identities.append({"pass": pass_number, "old_uuid": nid, "new_uuid": ids[nid],
                           "old_core": split["core"], "new_core": cores.get(nid)})
    return output, identities, collisions


def generate(pool: SourcePool, target_bytes: int, *, seed=SEED, start_pass=0):
    if target_bytes <= 0:
        raise FixtureError("generator source-byte target must be positive")
    root_id = new_id(seed, -1, f"corpus:{start_pass}:{target_bytes}")
    output = [{"id": root_id, "parent_id": None, "priority": 0, "name": "SYNTH real-density archive corpus",
               "note": None, "createdAt": 1793695284, "modifiedAt": 1793695284}]
    remap = {"schema": "archive-u0-remap/1", "seed": seed, "namespace": str(NS),
             "uuid_rule": "uuid5(NS, seed:pass:old-id)", "start_pass": start_pass,
             "target_source_bytes": target_bytes, "source_bytes_selected_before_closure": 0,
             "outside_pool_citations": "unchanged", "bare_8_hex_prose": "unchanged (not an identity token)",
             "selection": "whole-record source budget, then parent/citation closure and all source-collision definitions",
             "source_collision_rule": COLLISION_RULE, "inputs": pool.inputs, "identities": [], "source_collision": []}
    used = set(pool.reserved_cores)
    got, pass_number = 0, start_pass
    while got < target_bytes:
        chosen = set()
        for row in pool.records:
            if got >= target_bytes:
                break
            chosen.add(row["id"])
            got += pool.sizes[row["id"]]
        selected = pool.closed_selection(chosen)
        records, identities, collisions = clone_pass(pool, selected, pass_number, seed, used, root_id)
        output.extend(records)
        remap["identities"].extend(identities)
        remap["source_collision"].extend(collisions)
        pass_number += 1
    remap["source_bytes_selected_before_closure"] = got
    remap["source_records_in_pool"] = len(pool.records)
    remap["emitted_records_excluding_wrapper"] = len(output) - 1
    remap["source_bytes_after_closure"] = sum(pool.sizes[row["old_uuid"]] for row in remap["identities"])
    return output, remap


def write_corpus(directory: Path, name: str, records: list[dict], remap: dict) -> dict:
    """Write and parse back with the real builder/serializer/hash/reader."""
    directory.mkdir(parents=True, exist_ok=True)
    document = build_archive_document(records, nest=_archive_nest, node_id=records[0]["id"], name=name,
                                      description="Deterministic test corpus; not historical original bytes",
                                      exported_at="2026-11-03T08:41:24Z",
                                      source_cache={"epoch_number": 0, "epoch_id": "u0-synthetic", "adopted_sequence": 0})
    raw = serialize_archive(document).encode("utf-8")
    parsed = parse_archive(raw, nest=_archive_nest)
    assert nodes_sha256(parsed["nodes"]) == document["archive"]["nodes_sha256"]
    assert {r["id"]: r for r in parsed["nodes"]} == {r["id"]: r for r in records}
    path = directory / f"{name}.json"
    if path.exists() and path.read_bytes() != raw:
        raise FixtureError(f"generated fixture already has different frozen bytes: {path}")
    if not path.exists():
        path.write_bytes(raw)
    remap = {**remap, "generator_sha256": file_sha256(Path(__file__)),
             "output": {"path": path.name, "bytes": len(raw), "sha256": digest(raw), "nodes": len(records),
                        "nodes_sha256": parsed["archive"]["nodes_sha256"]}}
    remap_path = directory / f"{name}.remap.json"
    remap_raw = (json.dumps(remap, ensure_ascii=False, indent=2) + "\n").encode()
    if remap_path.exists() and remap_path.read_bytes() != remap_raw:
        raise FixtureError(f"remap manifest already has different frozen bytes: {remap_path}")
    if not remap_path.exists():
        remap_path.write_bytes(remap_raw)
    return {**remap["output"], "path": str(path), "remap_path": str(remap_path), "remap_sha256": digest(remap_raw)}


def record_generated_daily(root: Path, result: dict) -> None:
    manifest = load_manifest(root)
    pin = {key: result[key] for key in ("bytes", "sha256", "nodes", "nodes_sha256")}
    pin.update(path=str(Path(result["path"]).relative_to(root)), provenance="regenerated",
               reason="new healthy clone model from F1/F3′; 14 MB source budget plus identity closure, not old segment bytes")
    manifest["fixtures"]["F5"]["seg_daily_14"] = {"availability": "present", "files": [pin],
        "remap_path": result["remap_path"], "remap_sha256": result["remap_sha256"]}
    manifest["fixtures"]["F6"].update(availability="generator-only", provenance="generator-only",
        reason="maintained healthy generator available; full growth series not built")
    manifest["fixtures"]["F7"]["reason"] = "partition/log layouts not built; no equivalence claim"
    manifest["fixtures"]["F8"]["reason"] = "cadence replay recipe only; not built or executed"
    (root / "fixture-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
