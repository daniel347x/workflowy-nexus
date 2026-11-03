"""Explicit real-pool lane; no ordinary-suite discovery and no skip path."""

import json
from pathlib import Path

from archive_u0.fixtures import fixture_root
from archive_u0.generator import SEED, definition_core, generate, load_pool, record_generated_daily, write_corpus


def test_real_pool_daily_segment():
    root = fixture_root()
    pool = load_pool(root)
    assert len(pool.records) == 17304
    assert sorted(pool.definitions["IJ563O"]) == ["25f79856-173b-4024-a0c2-085ac245635e", "339796d8-3b36-4ac6-934f-ab09424d44a6"]
    records, remap = generate(pool, 14_000_000, seed=SEED, start_pass=9000)
    cores = [definition_core(row) for row in records if definition_core(row)]
    assert len(cores) == len(set(cores)) and not set(cores) & pool.reserved_cores
    assert set(pool.definitions["IJ563O"]) <= {row["old_uuid"] for row in remap["identities"]}
    assert remap["source_collision"]
    expected = min(pool.definitions["IJ563O"], key=lambda nid: (pool.by_id[nid]["createdAt"], nid))
    assert all(row["source_collision"]["chosen"] == expected for row in remap["source_collision"])
    ids = {row["id"] for row in records}
    assert all(row["parent_id"] in ids for row in records[1:])
    result = write_corpus(root / "generated", "seg_daily_14", records, remap)
    for key in ("sha256", "nodes_sha256", "remap_sha256"):
        assert len(result[key]) == 64
    record_generated_daily(root, result)
