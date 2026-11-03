"""Small ordinary cells, not real-density or Windows acceptance."""

import copy
import json
import re

import pytest

from archive_u0 import generator as g
from workflowy_mcp.archive_store import _archive_nest
from workflowy_mcp.node_archive import nodes_sha256, parse_archive

A = "10000000-0000-0000-0000-000000000001"
B = "20000000-0000-0000-0000-000000000002"
C = "30000000-0000-0000-0000-000000000003"
D = "40000000-0000-0000-0000-000000000004"
OUT = "90000000-0000-0000-0000-000000000009"


def tiny_pool():
    return g.SourcePool([
        {"id": A, "parent_id": None, "name": "[ap:ROOT00] 🌱 root", "note": f"[ap:IJ563O] {B} [ap:OUT000] {OUT} 20000000", "createdAt": 1},
        {"id": B, "parent_id": A, "name": "[ap:IJ563O] newer", "note": "[ap:ROOT00]", "createdAt": 3, "completed": True},
        {"id": C, "parent_id": A, "name": "[ap:IJ563O] earlier", "note": f"[ap:IJ563O] {D}", "createdAt": 2, "data": {"unknown": ["👩🏽‍💻", {"x": True}]}},
        {"id": D, "parent_id": C, "name": "[ap:LEAF00] leaf", "note": "[ap:ROOT00]", "createdAt": 4},
    ], {"OUT000", "ABC123"})


def test_determinism_and_real_authority_roundtrip(tmp_path):
    pool = tiny_pool()
    before = copy.deepcopy(pool.records)
    records, remap = g.generate(pool, sum(pool.sizes.values()) * 2, start_pass=9000)
    again, again_remap = g.generate(pool, sum(pool.sizes.values()) * 2, start_pass=9000)
    assert records == again and remap == again_remap
    first = g.write_corpus(tmp_path / "a", "cell", records, remap)
    second = g.write_corpus(tmp_path / "b", "cell", again, again_remap)
    assert (tmp_path / "a/cell.json").read_bytes() == (tmp_path / "b/cell.json").read_bytes()
    assert first["sha256"] == second["sha256"] and first["nodes_sha256"] == second["nodes_sha256"]
    assert first["remap_sha256"] == second["remap_sha256"]
    parsed = parse_archive((tmp_path / "a/cell.json").read_bytes(), nest=_archive_nest)
    assert nodes_sha256(parsed["nodes"]) == first["nodes_sha256"]
    assert pool.records == before


def test_identity_references_parents_unknowns_and_seed():
    pool = tiny_pool()
    records, remap = g.generate(pool, sum(pool.sizes.values()) * 2)
    by = {row["id"]: row for row in records}
    cores = [g.definition_core(row) for row in records if g.definition_core(row)]
    assert len(cores) == len(set(cores)) == 8
    assert not set(cores) & pool.reserved_cores
    assert all(re.fullmatch("[A-Z0-9]{6}", core) for core in cores)
    for pass_number in (0, 1):
        identities = {row["old_uuid"]: row for row in remap["identities"] if row["pass"] == pass_number}
        root = by[identities[A]["new_uuid"]]
        assert f"[ap:{identities[C]['new_core']}]" in root["note"]
        assert identities[B]["new_uuid"] in root["note"]
        assert f"[ap:OUT000] {OUT} 20000000" in root["note"]
        for old, identity in identities.items():
            clone = by[identity["new_uuid"]]
            assert clone["parent_id"] in by
            if old != A:
                assert clone["parent_id"] == identities[pool.by_id[old]["parent_id"]]["new_uuid"]
        assert by[identities[C]["new_uuid"]]["data"] == pool.by_id[C]["data"]
        assert by[identities[B]["new_uuid"]]["completed"] is True
    changed, _ = g.generate(pool, sum(pool.sizes.values()) * 2, seed="different")
    assert changed != records


def test_ruling_keeps_both_definitions_and_records_every_collision():
    pool = tiny_pool()
    records, remap = g.generate(pool, 1)
    identities = {row["old_uuid"]: row for row in remap["identities"]}
    assert set(identities) == {A, B, C, D}  # closure, not a dangling target
    assert identities[B]["new_core"] != identities[C]["new_core"]
    by = {row["id"]: row for row in records}
    assert f"[ap:{identities[C]['new_core']}]" in by[identities[A]["new_uuid"]]["note"]
    assert remap["source_collision"]
    for row in remap["source_collision"]:
        collision = row["source_collision"]
        assert collision == {"core": "IJ563O", "definitions": [B, C], "chosen": C, "rule": g.COLLISION_RULE}
    pool.by_id[B]["createdAt"] = 2
    tied = g.SourcePool(pool.records, pool.reserved_cores)
    assert tied.chosen["IJ563O"] == B


def test_written_hash_and_remap_manifest(tmp_path):
    pool = tiny_pool()
    records, remap = g.generate(pool, 1)
    result = g.write_corpus(tmp_path, "cell", records, remap)
    emitted = json.loads((tmp_path / "cell.remap.json").read_text())
    assert emitted["seed"] == g.SEED and emitted["output"]["sha256"] == result["sha256"]
    assert g.file_sha256(tmp_path / "cell.remap.json") == result["remap_sha256"]
    assert g.write_corpus(tmp_path, "cell", records, remap) == result
    with pytest.raises(g.FixtureError, match="different frozen bytes"):
        g.write_corpus(tmp_path, "cell", *g.generate(pool, 1, seed="changed"))
